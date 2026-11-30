"""Upload tools: new models, new versions, images, datasheets and detail edits.

Everything is checked here before any file is staged, against the rules the API
itself serves (falling back to the mirrored copy below), so a refused upload
stages nothing. Files go to the API's staging route,
then straight to the storage URL it returns (without the API token), then
the model route gets the staged tickets.
"""

from __future__ import annotations

import os
import re
import tempfile
import zipfile
from collections.abc import Mapping
from contextlib import ExitStack
from dataclasses import dataclass
from pathlib import Path
from typing import Annotated, Any, Literal
from urllib.parse import urlsplit

from mcp.types import ToolAnnotations
from pydantic import Field

from .api import ApiClient
from .config import Settings
from .errors import CommunityCADError
from .tooling import titled_tool

MAX_FILE_BYTES = 250 * 1024 * 1024
MAX_IMAGES = 10
MAX_DATASHEETS = 5
MAX_TAGS = 20

MODEL_TYPES = {
    "step", "stp", "stl", "obj", "3mf", "sldprt", "sldasm", "f3d", "fcstd",
    "dxf", "svg", "slddrw",
    "c2d", "nc", "gcode", "tap", "cnc",
    "zip",
}  # fmt: skip
IMAGE_TYPES = {"jpg": "image/jpeg", "jpeg": "image/jpeg", "png": "image/png", "gif": "image/gif", "webp": "image/webp"}
DATASHEET_TYPES = {"pdf": "application/pdf"}


# -- upload rules -----------------------------------------------------------------------
#
# Checked before anything is sent, so a refused upload sends nothing and uses nothing.
# The API serves its own rules at GET /v1/models/rules and live_rules() prefers them;
# the tables below are the fallback for when they can't be read, and the source for the
# tool descriptions, which are built at startup before anyone is signed in. A fallback
# that disagrees can only be wrong by refusing a model the website would accept, so it
# is deliberately the more lenient of the two wherever they differ.


@dataclass(frozen=True)
class UploadRules:
    min_description: int
    min_readme: int
    min_notes: int
    min_images: int
    # Section name -> words a heading may use for it. Matched as substrings of a
    # normalised heading, so a word here also covers its plural and any surrounding text.
    readme_sections: Mapping[str, tuple[str, ...]]
    # SPDX id -> what to tell the user about it. The user picks one; we never do.
    licenses: Mapping[str, str]
    # Which sourcing choices the signed-in account may use. Empty means unknown, so
    # offer what the tool declares and let the API refuse what the account can't have.
    sourcing_choices: tuple[str, ...] = ()


_LOCAL_RULES = UploadRules(
    min_description=80,
    min_readme=400,
    min_notes=20,
    min_images=1,
    readme_sections={
        "What it is": ("what it is", "what is it", "overview", "about", "description", "introduction", "summary"),
        "Dimensions": ("dimension", "specification", "specs", "size", "measurement"),
        "How to use": ("how to use", "usage", "use", "printing", "print", "assembly", "assembling", "mounting", "install"),
        "Materials": ("material", "hardware", "bill of materials", "bom", "parts list"),
    },
    licenses={
        "MIT": "MIT: permissive, minimal restrictions",
        "Apache-2.0": "Apache 2.0: permissive, with a patent grant",
        "GPL-3.0": "GPL v3: copyleft, derivatives must use the same licence",
        "BSD-3-Clause": "BSD 3-Clause: permissive, no endorsement clause",
        "CC-BY-4.0": "CC BY 4.0: free use with attribution (common for design files)",
        "CC-BY-SA-4.0": "CC BY-SA 4.0: attribution and share-alike",
        "CC0-1.0": "CC0: public domain dedication, no restrictions",
    },
)


def rules() -> UploadRules:
    """The mirrored rules, with no API call.

    Used where there can't be one: the tool descriptions are built when the server
    starts, before any request and while the user may still be signed out, so the
    numbers an agent reads come from here. The checks themselves use live_rules().
    """
    return _LOCAL_RULES


# Live rules per account. `sourcing_choices` depends on who is asking, so these are
# never shared between sign-ins; the key is a one-way fingerprint, never the token.
_LIVE_RULES: dict[str, UploadRules] = {}


def _parsed_rules(data: Mapping[str, Any]) -> UploadRules:
    """The API's rules response. Raises if it isn't the shape we know, and the caller
    falls back to the mirror rather than enforcing something half-read."""
    local = rules()
    sections: dict[str, tuple[str, ...]] = {}
    for section in data["readme_sections"]:
        name, headings = section["name"], section["accepted_headings"]
        if not isinstance(name, str) or not headings:
            raise ValueError("a README section arrived without a name or headings")
        # Union with the mirror, never a replacement. The API's wordings are canonical
        # ("dimensions"); ours are deliberately shorter so they also match a singular
        # heading. Taking both can only accept more, and accepting more than the API
        # does costs a clear refusal from it, while accepting less refuses uploads the
        # website takes -- the failure this mirror has already caused once.
        words = tuple(str(h).lower() for h in headings)
        sections[name] = words + tuple(w for w in local.readme_sections.get(name, ()) if w not in words)
    if not sections:
        raise ValueError("no README sections in the rules")
    licenses = {spdx: local.licenses.get(spdx, spdx) for spdx in data["licenses"]}
    if not licenses:
        raise ValueError("no licences in the rules")
    return UploadRules(
        min_description=int(data["min_description_chars"]),
        min_readme=int(data["min_readme_chars"]),
        min_notes=int(data["min_version_notes_chars"]),
        min_images=int(data["min_images"]),
        readme_sections=sections,
        licenses=licenses,
        sourcing_choices=tuple(str(c) for c in data.get("sourcing_choices") or ()),
    )


async def live_rules(api: ApiClient) -> UploadRules:
    """The rules the API itself enforces, falling back to the mirror.

    Never raises and never blocks an upload: if the rules can't be read -- signed out,
    offline, or a response we don't recognise -- the mirror decides, and the API has the
    last word anyway when the upload is submitted.
    """
    fingerprint = api.token_fingerprint
    if fingerprint is None:
        return rules()  # the endpoint needs a token
    if fingerprint not in _LIVE_RULES:
        try:
            _LIVE_RULES[fingerprint] = _parsed_rules(await api.upload_rules())
        except Exception:  # noqa: BLE001 -- see below
            # Deliberately everything. These rules only decide which of two agreeing
            # tables is used; nothing about reading them is worth failing an upload
            # the user asked for, and the API checks again when it is submitted.
            return rules()
    return _LIVE_RULES[fingerprint]


async def rules_in_force(api: ApiClient) -> tuple[UploadRules, bool]:
    """The rules a check will use, and whether they came from the API rather than the
    built-in copy -- worth saying out loud, so a drift between the two is visible."""
    r = await live_rules(api)
    return r, r is not _LOCAL_RULES


_HEADING = re.compile(r"^\s{0,3}#{1,6}\s+(.+?)\s*#*\s*$", re.M)
_MARKUP = re.compile(r"[*_`]+")
_NUMBERING = re.compile(r"^\d+\s*[.)\-:]*\s*")


def _headings(text: str) -> list[str]:
    """Headings of any level, lowercased, with emphasis markup and leading numbering
    taken out -- so `## **2. Measurements**` matches the same as `## Measurements`, the
    way the API matches them. Being lenient here is deliberate: this check must never
    refuse a heading the website accepts."""
    found = []
    for raw in _HEADING.findall(text):
        heading = _NUMBERING.sub("", _MARKUP.sub("", raw).lower().strip())
        found.append(heading.strip())
    return found


# Never put these in a zipped folder.
SKIP_DIRS = {".venv", "venv", "node_modules", "__pycache__"}


# -- local checks ----------------------------------------------------------------


def readme_missing(readme: str | None, r: UploadRules | None = None) -> list[str]:
    """What the README lacks, in the API's wording. Empty when it passes."""
    r = r or rules()
    text = (readme or "").strip()
    if not text:
        return ["README"]
    headings = _headings(text)
    missing = [
        f"README section: {name}"
        for name, words in r.readme_sections.items()
        if not any(w in h for h in headings for w in words)
    ]
    if len(text) < r.min_readme:
        missing.append(f"README too short ({len(text)} of {r.min_readme} characters)")
    return missing


def description_missing(description: str | None, r: UploadRules | None = None) -> list[str]:
    n = len((description or "").strip())
    least = (r or rules()).min_description
    return [] if n >= least else [f"description too short ({n} of {least} characters)"]


# What `own` means: the site won't add its own buy links. There is no parameter for the
# user's links -- those are added on the website -- so the wording must not imply one.
# Which choices an account may use isn't fixed, so don't promise all three are available.
SOURCING_HELP = (
    "Where to buy the part: auto (let the site find sources), own (don't add the site's "
    "sources; the user adds their own buy links on the model page afterwards), none. Ask the "
    "user. If the site refuses the choice, pass on what it says rather than picking another."
)

# Setting original_author freezes the model's licence, which is the point: it protects
# work credited to someone else from having its terms changed later. It also means this
# must never be filled in speculatively.
ORIGINAL_AUTHOR_HELP = (
    "Who originally made the design, when the user is re-publishing someone else's work. "
    "Only ever what the user tells you -- never guessed, and never the user's own name for "
    "their own work. Setting it locks the model's licence, so it can't be changed afterwards."
)


# Said once a model credits someone else. Whether the lock engages is the site's call, so
# this says "can" and doesn't promise either way.
LICENSE_LOCK_NOTE = (
    " It credits another author, which can lock the licence, so a later licence change may be refused."
)


def check_source_url(raw: str | None) -> str | None:
    """The page a design came from. Only obvious nonsense is refused here: the site decides
    what it accepts, and this check must not turn away a link the website would take."""
    url = (raw or "").strip()
    if not url:
        return None
    parts = urlsplit(url)
    if parts.scheme not in ("http", "https") or not parts.netloc:
        raise CommunityCADError(
            "invalid_request",
            f"The source {url!r} isn't a web address. Give the http(s) link to the page the "
            "design came from, or leave it out. Nothing was uploaded.",
        )
    return url


# -- the page schema ---------------------------------------------------------------------
#
# What a complete model page needs, as data an agent can ask for before it tries to
# upload one. Two tiers, settled deliberately and not to be extended: `required` blocks
# a submission, `suggested` never does. A third "should have" tier was considered and
# declined. The tool's own structural arguments are listed separately, because they are
# mandatory parameters rather than documentation rules and must not become a tier.


def build_page_schema(r: UploadRules, *, live: bool) -> dict[str, Any]:
    """The page schema, built from the rules in force so it can never disagree with
    what `upload_model` actually enforces."""
    sections = {
        name: {"accepted_headings": sorted(words), "example": f"## {name}"}
        for name, words in r.readme_sections.items()
    }
    return {
        "for_tool": "upload_model",
        "rules_from": "the CommunityCAD API" if live else "this client's built-in copy",
        "required": {
            "description": {
                "rule": f"at least {r.min_description} characters",
                "why": "what the part is, from what the user and the CAD actually say",
            },
            "readme_markdown": {
                "rule": f"at least {r.min_readme} characters, with a heading for each section below",
                "sections": sections,
                "why": "someone deciding whether the part fits reads this first",
            },
            "image_paths": {
                "rule": f"at least {r.min_images}",
                "why": "a page with no picture of the part is not usable",
            },
            "license": {
                "rule": "required when visibility is public; optional when private",
                "choices": dict(r.licenses),
                "why": "the user must choose it; never pick one for them",
            },
            "notes": {
                "rule": f"at least {r.min_notes} characters, on upload_version only",
                "why": "what changed, so the version history means something",
            },
        },
        "suggested": {
            "tags": {"rule": f"up to {MAX_TAGS}", "why": "how the part gets found"},
            "datasheet_paths": {
                "rule": f"up to {MAX_DATASHEETS} PDFs",
                "why": "attach the part's datasheet when it has one; its text becomes searchable",
            },
            "image_captions": {"rule": "one per image", "why": "says what each picture shows"},
            "sourcing": {
                "rule": "auto, own or none"
                + (f"; this account may use: {', '.join(r.sourcing_choices)}" if r.sourcing_choices else ""),
                "why": "whether the site adds its own buy links",
            },
            "source_url": {"rule": "a web address", "why": "where the design came from, if not the user's own"},
            "original_author": {
                "rule": "a name, only from what the user says",
                "why": "credits the original maker; setting it can lock the licence",
            },
        },
        "always_given": {
            "path": "the CAD file or a folder to zip",
            "title": "3 to 200 characters",
            "visibility": "public or private, the user's explicit choice",
            "is_mature": "18+ or not, the user's explicit answer",
        },
        "notes": [
            "Missing anything under `required` means nothing is uploaded and nothing is used.",
            "Nothing under `suggested` ever blocks an upload.",
            "Never invent dimensions or a licence: ask the user.",
        ],
    }


# Suggested-tier fields and what to say when a page hasn't got one. The keys are the
# schema's own field names, so the two can't drift; a test pins that. None of this ever
# blocks anything -- it is what would make a page better, said once, after it worked.
SUGGESTED_NOTES = {
    "tags": "no tags, so it is harder to find",
    "datasheet_paths": "no datasheet attached",
    "image_captions": "no captions on the pictures",
    "sourcing": "no sourcing choice, so the site won't add buy links",
    "source_url": "no link to where the design came from",
    "original_author": "no original author credited",
}


def suggested_for_upload(**given: Any) -> list[str]:
    """What the upload left out of the suggested tier, in the schema's field order."""
    return [note for field, note in SUGGESTED_NOTES.items() if not given.get(field)]


def suggested_for_model(model: Mapping[str, Any]) -> list[str]:
    """The same, read off a model as the API returns it. `sourcing` isn't in a model's
    details, so it is not guessed at -- an unreportable field is left unreported."""
    images = model.get("images") or []
    have = {
        "tags": bool(model.get("tags")),
        "datasheet_paths": bool(model.get("datasheet_count") or model.get("datasheets")),
        "image_captions": bool(images) and all(i.get("caption") for i in images if isinstance(i, dict)),
        "sourcing": True,
        "source_url": bool(model.get("source_url")),
        "original_author": bool(model.get("original_author")),
    }
    return [note for field, note in SUGGESTED_NOTES.items() if not have[field]]


def _tag_names(value: Any) -> list[str]:
    """A model's tags as the API returns them: plain strings, or objects with a name."""
    names = []
    for tag in value or []:
        name = (tag.get("name") or tag.get("slug")) if isinstance(tag, dict) else tag
        if isinstance(name, str) and name.strip():
            names.append(name.strip())
    return names


def _with_tags(current: list[str], wanted: list[str]) -> list[str]:
    """The model's tags plus the wanted ones: order kept, no duplicates, ignoring case
    so adding "PCB" to "pcb" doesn't produce both."""
    tags = list(current)
    seen = {t.casefold() for t in tags}
    for tag in wanted:
        if tag.casefold() not in seen:
            seen.add(tag.casefold())
            tags.append(tag)
    return tags


def documentation_error(missing: list[str], **extra: Any) -> CommunityCADError:
    return CommunityCADError(
        "documentation_missing",
        "Nothing was uploaded and no upload was used: the documentation is incomplete. "
        "Fill in what's listed in `missing` from what the user and the files actually say "
        "(ask the user for anything you don't know, never invent dimensions), then try again.",
        missing=missing,
        **extra,
    )


def license_error(r: UploadRules | None = None) -> CommunityCADError:
    return CommunityCADError(
        "license_required",
        "A public model needs a licence, and the user must choose it. Show them the options in "
        "`licenses` and ask; don't pick one for them. Nothing was uploaded.",
        licenses=(r or rules()).licenses,
    )


def _ext(path: Path) -> str:
    return path.suffix.lower().lstrip(".")


def _existing_file(raw: str, what: str) -> Path:
    path = Path(raw).expanduser()
    if not path.is_file():
        raise CommunityCADError("invalid_request", f"The {what} {raw!r} isn't a file on this computer.")
    return path


def _check_size(path: Path, label: str | None = None) -> int:
    size = path.stat().st_size
    if size == 0:
        raise CommunityCADError("invalid_request", f"{label or path.name} is empty.")
    if size > MAX_FILE_BYTES:
        raise CommunityCADError(
            "file_too_large",
            f"{label or path.name} is {size / 2**20:.0f} MB; uploads can be at most 250 MB. Nothing was uploaded.",
        )
    return size


def _typed_files(raws: list[str], types: dict[str, str] | set[str], what: str, plural: str) -> list[Path]:
    paths = []
    for raw in raws:
        path = _existing_file(raw, what)
        if _ext(path) not in types:
            allowed = ", ".join(sorted(types))
            raise CommunityCADError(
                "invalid_request", f"{path.name} isn't a supported {what} type. {plural} can be: {allowed}."
            )
        _check_size(path)
        paths.append(path)
    return paths


def _optional_list(values: list[str] | None, n: int, name: str) -> list[str | None]:
    if values is None:
        return [None] * n
    if len(values) != n:
        raise CommunityCADError("invalid_request", f"Give one {name} per file ({n}), or none.")
    return [v.strip() or None for v in values]


def check_model_source(raw: str) -> Path:
    """The model file or folder to upload; a folder is zipped later."""
    path = Path(raw).expanduser()
    if path.is_dir():
        if not any(_folder_files(path)):
            raise CommunityCADError("invalid_request", f"The folder {raw!r} has no files to upload.")
        return path
    if not path.is_file():
        raise CommunityCADError("invalid_request", f"{raw!r} isn't a file or folder on this computer.")
    if _ext(path) not in MODEL_TYPES:
        raise CommunityCADError(
            "invalid_request",
            f"{path.name} isn't a supported model file. Use one of: {', '.join(sorted(MODEL_TYPES))}, "
            "or pass a folder to upload it as a ZIP.",
        )
    _check_size(path)
    return path


# -- folders --------------------------------------------------------------------------


def _folder_files(root: Path):
    """Files under root, skipping hidden ones, virtualenvs, node_modules, caches and links."""
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = sorted(d for d in dirnames if not d.startswith(".") and d not in SKIP_DIRS)
        for name in sorted(filenames):
            p = Path(dirpath) / name
            if name.startswith(".") or p.is_symlink() or not p.is_file():
                continue
            yield p


def zip_folder(root: Path, dest_dir: Path) -> Path:
    """Zip a folder into dest_dir/<folder>.zip (paths inside are relative to the folder)."""
    dest = dest_dir / f"{root.name or 'model'}.zip"
    with zipfile.ZipFile(dest, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for p in _folder_files(root):
            zf.write(p, p.relative_to(root).as_posix())
    _check_size(dest, f"The zipped folder {root.name}")
    return dest


# -- staging ---------------------------------------------------------------------------


@dataclass
class Staged:
    ticket: str
    name: str


async def stage(api: ApiClient, path: Path) -> Staged:
    """POST /v1/uploads, then send the file to the URL it returns."""
    size = path.stat().st_size
    # CAD types have no reliable MIME type; the API goes by the file name.
    content_type = {**IMAGE_TYPES, **DATASHEET_TYPES, "zip": "application/zip"}.get(_ext(path))
    ticket = await api.stage_upload(path.name, size, content_type)
    max_bytes = ticket.get("max_bytes")
    if isinstance(max_bytes, int) and size > max_bytes:
        raise CommunityCADError(
            "file_too_large", f"{path.name} is larger than the {max_bytes // 2**20} MB CommunityCAD accepts."
        )
    upload = ticket.get("upload") or {}
    await api.send_staged(upload.get("method") or "PUT", upload["url"], upload.get("headers") or {}, path, size)
    return Staged(ticket=ticket["staged_upload"], name=path.name)


# -- tools ------------------------------------------------------------------------------

READ_ONLY = ToolAnnotations(readOnlyHint=True, openWorldHint=True)
WRITE = ToolAnnotations(readOnlyHint=False, destructiveHint=False, idempotentHint=False, openWorldHint=True)
EDIT = ToolAnnotations(readOnlyHint=False, destructiveHint=True, idempotentHint=True, openWorldHint=True)

Visibility = Literal["public", "private"]


def register(mcp, api: ApiClient, settings: Settings, tool_errors, model_ref) -> None:
    tool = titled_tool(mcp)

    def page(data: dict[str, Any]) -> str | None:
        return data.get("page_url") or (settings.model_url(data["uuid"]) if data.get("uuid") else None)

    @tool(title="What a page needs", annotations=READ_ONLY)
    @tool_errors
    async def page_schema() -> dict:
        """What a complete CommunityCAD model page needs, before trying to upload one:
        which fields block a submission and which only improve the page, with the rule and
        the reason for each, the licences to offer and the README sections. Read this first
        when the user wants to publish something. Needs no permission and uploads nothing."""
        r, live = await rules_in_force(api)
        return build_page_schema(r, live=live)

    @tool(title="Upload a model", annotations=WRITE)
    @tool_errors
    async def upload_model(
        path: Annotated[str, Field(description="The CAD file, or a folder to upload as a ZIP (hidden files, .venv, node_modules and __pycache__ are left out).")],
        title: Annotated[str, Field(min_length=3, max_length=200)],
        description: Annotated[str, Field(description=f"What the part is, at least {rules().min_description} characters, from what the user and the CAD say.", max_length=5000)],
        readme_markdown: Annotated[
            str,
            Field(description=f"Markdown with the sections What it is, Dimensions, How to use and Materials (at least ~{rules().min_readme} characters). Never invent dimensions.", max_length=100_000),
        ],
        visibility: Annotated[Visibility, Field(description="The user's choice. Always ask.")],
        is_mature: Annotated[bool, Field(description="18+ (adult content, firearms or firearm parts, graphic content). Always ask.")],
        image_paths: Annotated[list[str], Field(description="At least one picture of the part (JPEG, PNG, GIF or WebP).", max_length=MAX_IMAGES)],
        license: Annotated[str | None, Field(description="SPDX id the user chose, required for public: " + ", ".join(rules().licenses) + ".")] = None,
        tags: Annotated[list[str] | None, Field(max_length=MAX_TAGS)] = None,
        sourcing: Annotated[Literal["auto", "own", "none"] | None, Field(description=SOURCING_HELP)] = None,
        source_url: Annotated[str | None, Field(description="Where the design came from, when it isn't the user's own work: the page it was downloaded from. Only what the user tells you.")] = None,
        original_author: Annotated[str | None, Field(description=ORIGINAL_AUTHOR_HELP)] = None,
        image_captions: Annotated[list[str] | None, Field(description="One caption per image, or none.")] = None,
        datasheet_paths: Annotated[list[str] | None, Field(description="PDF datasheets. Attach the part's datasheet when it has one.", max_length=MAX_DATASHEETS)] = None,
        datasheet_titles: Annotated[list[str] | None, Field(description="One title per datasheet, or none.")] = None,
    ) -> dict:
        """Upload a new model to CommunityCAD (public or private) from a file or folder, with
        pictures, README and optional datasheets. Only after the user explicitly said yes and
        chose the visibility, the licence (for public) and whether it's 18+. Nothing is uploaded
        when documentation is missing. Same moderation as the website. Returns the page link."""
        r = await live_rules(api)
        missing = description_missing(description, r) + readme_missing(readme_markdown, r)
        if len(image_paths) < r.min_images:
            # "one" rather than "1" keeps the API's own wording for the usual case.
            least = "one" if r.min_images == 1 else str(r.min_images)
            missing.append(f"at least {least} image{'' if r.min_images == 1 else 's'}")
        needs_license = visibility == "public" and not (license or "").strip()
        if missing:
            raise documentation_error(missing, license_required=True if needs_license else None)
        if needs_license:
            raise license_error(r)
        credit_url = check_source_url(source_url)
        credit_author = (original_author or "").strip() or None
        source = check_model_source(path)
        images = _typed_files(image_paths, IMAGE_TYPES, "image", "Images")
        captions = _optional_list(image_captions, len(images), "caption")
        sheets = _typed_files(datasheet_paths or [], DATASHEET_TYPES, "datasheet", "Datasheets")
        titles = _optional_list(datasheet_titles, len(sheets), "datasheet title")

        with ExitStack() as stack:
            if source.is_dir():
                tmp = Path(stack.enter_context(tempfile.TemporaryDirectory(prefix="communitycad-")))
                source = zip_folder(source, tmp)
            model_file = await stage(api, source)
            staged_images = [await stage(api, p) for p in images]
            staged_sheets = [await stage(api, p) for p in sheets]

        body = {
            "staged_upload": model_file.ticket,
            "title": title.strip(),
            "description": description.strip(),
            "readme_markdown": readme_markdown.strip(),
            "tags": [t.strip() for t in tags or [] if t.strip()],
            "visibility": visibility,
            "license": (license or "").strip() or None,
            "is_mature": is_mature,
            "sourcing": sourcing,
            "source_url": credit_url,
            "original_author": credit_author,
            "images": [{"staged_upload": s.ticket, "caption": c} for s, c in zip(staged_images, captions)],
            "datasheets": [{"staged_upload": s.ticket, "title": t} for s, t in zip(staged_sheets, titles)],
        }
        data = await api.create_model(body)
        out = {k: data.get(k) for k in ("id", "uuid", "visibility", "status", "created_via")}
        out["page_url"] = page(data)
        out["uploaded_file"] = model_file.name
        suggested = suggested_for_upload(
            tags=tags, datasheet_paths=datasheet_paths, image_captions=image_captions,
            sourcing=sourcing, source_url=credit_url, original_author=credit_author,
        )
        if suggested:
            out["suggested"] = suggested
        processing = " It's still processing; previews appear in a few minutes." if data.get("status") == "processing" else ""
        credit = LICENSE_LOCK_NOTE if credit_author else ""
        out["message"] = f"Uploaded as a {data.get('visibility', visibility)} model: {out['page_url']}.{processing}{credit}"
        return {k: v for k, v in out.items() if v is not None}

    @tool(title="Upload a new version", annotations=WRITE)
    @tool_errors
    async def upload_version(
        model_id: Annotated[str, Field(description="The user's own model (id or page URL).")],
        path: Annotated[str, Field(description="The new CAD file, or a folder to upload as a ZIP.")],
        notes: Annotated[str, Field(description=f"What changed, at least {rules().min_notes} characters.", max_length=5000)],
        readme_markdown: Annotated[
            str | None,
            Field(description="The refreshed README (same sections as upload_model). Send it when dimensions or usage changed.", max_length=100_000),
        ] = None,
    ) -> dict:
        """Upload a new version of the user's own model. Only after the user's explicit yes.
        Write real notes on what changed, and refresh the README when dimensions changed.
        Nothing is sent when the notes or README fall short."""
        ref = model_ref(model_id)
        missing = []
        r = await live_rules(api)
        least = r.min_notes
        if len(notes.strip()) < least:
            missing.append(f"version notes too short ({len(notes.strip())} of {least} characters)")
        if readme_markdown is not None:
            missing += readme_missing(readme_markdown, r)
        if missing:
            raise documentation_error(missing)
        source = check_model_source(path)
        with ExitStack() as stack:
            if source.is_dir():
                tmp = Path(stack.enter_context(tempfile.TemporaryDirectory(prefix="communitycad-")))
                source = zip_folder(source, tmp)
            staged = await stage(api, source)
        body = {"staged_upload": staged.ticket, "notes": notes.strip(), "readme_markdown": readme_markdown.strip() if readme_markdown else None}
        data = await api.create_version(ref, body)
        out = {
            "model_id": data.get("model_id", ref),
            "version_number": data.get("version_number"),
            "page_url": data.get("page_url") or settings.model_url(ref),
            "uploaded_file": staged.name,
        }
        out["message"] = f"Uploaded version {out['version_number']}: {out['page_url']}."
        return {k: v for k, v in out.items() if v is not None}

    @tool(title="Add images", annotations=WRITE)
    @tool_errors
    async def add_images(
        model_id: Annotated[str, Field(description="The user's own model (id or page URL).")],
        paths: Annotated[list[str], Field(description="JPEG, PNG, GIF or WebP pictures.", min_length=1, max_length=MAX_IMAGES)],
        captions: Annotated[list[str] | None, Field(description="One caption per image, or none.")] = None,
    ) -> dict:
        """Add pictures to the user's own model. Only after the user's explicit yes."""
        ref = model_ref(model_id)
        images = _typed_files(paths, IMAGE_TYPES, "image", "Images")
        caps = _optional_list(captions, len(images), "caption")
        staged = [await stage(api, p) for p in images]
        data = await api.add_images(ref, [{"staged_upload": s.ticket, "caption": c} for s, c in zip(staged, caps)])
        return _added(data, ref, "picture")

    @tool(title="Add datasheets", annotations=WRITE)
    @tool_errors
    async def add_datasheets(
        model_id: Annotated[str, Field(description="The user's own model (id or page URL).")],
        paths: Annotated[list[str], Field(description="PDF datasheets.", min_length=1, max_length=MAX_DATASHEETS)],
        titles: Annotated[list[str] | None, Field(description="One title per datasheet, or none.")] = None,
    ) -> dict:
        """Attach PDF datasheets to the user's own model (their text becomes searchable after a
        few minutes). Only after the user's explicit yes."""
        ref = model_ref(model_id)
        sheets = _typed_files(paths, DATASHEET_TYPES, "datasheet", "Datasheets")
        names = _optional_list(titles, len(sheets), "datasheet title")
        staged = [await stage(api, p) for p in sheets]
        data = await api.add_datasheets(ref, [{"staged_upload": s.ticket, "title": t} for s, t in zip(staged, names)])
        return _added(data, ref, "datasheet")

    def _added(data: dict[str, Any], ref: str, noun: str) -> dict:
        n = data.get("added")
        url = settings.model_url(ref)
        return {
            "added": n,
            "page_url": url,
            "message": f"Added {n} {noun}{'s' if n != 1 else ''} to {url}.",
        }

    @tool(title="Edit a model", annotations=EDIT)
    @tool_errors
    async def edit_model(
        model_id: Annotated[str, Field(description="The user's own model (id or page URL).")],
        title: Annotated[str | None, Field(min_length=3, max_length=200)] = None,
        description: Annotated[str | None, Field(max_length=5000)] = None,
        readme_markdown: Annotated[str | None, Field(description="The whole new README (same sections as upload_model).", max_length=100_000)] = None,
        tags: Annotated[
            list[str] | None,
            Field(description="Tags to add. They're added to the model's existing tags, so send only the new ones. To remove a tag, send the full list you want to keep with replace_tags=true.", max_length=MAX_TAGS),
        ] = None,
        replace_tags: Annotated[
            bool,
            Field(description="True: `tags` becomes the model's whole tag list and anything not in it is removed. Only with the user's explicit yes to losing the others."),
        ] = False,
        license: Annotated[str | None, Field(description="SPDX id the user chose: " + ", ".join(rules().licenses) + ".")] = None,
        visibility: Annotated[Visibility | None, Field(description="The user's choice.")] = None,
        source_url: Annotated[str | None, Field(description="Where the design came from, when it isn't the user's own work. Only what the user tells you.")] = None,
        original_author: Annotated[str | None, Field(description=ORIGINAL_AUTHOR_HELP)] = None,
        is_mature: Annotated[bool | None, Field(description="18+ (adult content, firearms or firearm parts, graphic content). Only with the user's explicit yes to this exact change; never decided for them.")] = None,
        sourcing: Annotated[Literal["auto", "own", "none"] | None, Field(description=SOURCING_HELP)] = None,
    ) -> dict:
        """Change details of the user's own model: title, description, README, tags, licence,
        visibility, the credit for work that started as someone else's, the 18+ flag and
        sourcing. Only after the user's explicit yes to the exact change. Tags are added to the ones already there;
        removing any needs replace_tags and the user's explicit yes. Setting original_author
        locks the licence. Doesn't use an upload. Nothing can be deleted with these tools."""
        ref = model_ref(model_id)
        if tags is None and replace_tags:
            raise CommunityCADError(
                "invalid_request", "replace_tags needs the `tags` list that should replace them."
            )
        if not any(
            v is not None
            for v in (title, description, readme_markdown, tags, visibility, source_url,
                      original_author, is_mature, sourcing)
        ) and not (license or "").strip():
            raise CommunityCADError("invalid_request", "Nothing to change: pass at least one field.")

        # Before anything is read or sent, so a refused edit changes nothing.
        r = await live_rules(api)
        missing = (description_missing(description, r) if description is not None else []) + (
            readme_missing(readme_markdown, r) if readme_markdown is not None else []
        )
        if missing:
            raise documentation_error(missing)

        model: dict[str, Any] | None = None
        unreadable = False

        async def current() -> dict[str, Any] | None:
            """The model as it is now, read at most once. None when it can't be read."""
            nonlocal model, unreadable
            if model is None and not unreadable:
                try:
                    model = await api.model(ref)
                except Exception:  # noqa: BLE001
                    # Everything, deliberately. This read only ever improves the answer --
                    # merging tags, checking a licence, saying what the page still lacks --
                    # and must never be the reason an edit the user asked for fails. Callers
                    # that cannot work without it (the tag merge) check `unreadable`.
                    unreadable = True
            return model

        body: dict[str, Any] = {}
        if title is not None:
            body["title"] = title.strip()
        if description is not None:
            body["description"] = description.strip()
        if readme_markdown is not None:
            body["readme_markdown"] = readme_markdown.strip()
        if license is not None and license.strip():
            body["license"] = license.strip()
        if visibility is not None:
            body["visibility"] = visibility
        if source_url is not None:
            body["source_url"] = check_source_url(source_url)
        if original_author is not None and original_author.strip():
            body["original_author"] = original_author.strip()
        if is_mature is not None:
            body["is_mature"] = is_mature
        if sourcing is not None:
            # Which choices the account may use is the site's call, so it isn't checked
            # here: a refusal from the API carries its own reason.
            body["sourcing"] = sourcing

        # The API replaces the whole tag set, so the tags to keep are worked out here
        # first: sending only the new ones would drop every tag the model already had.
        tag_change: dict[str, list[str]] | None = None
        if tags is not None:
            wanted = [t.strip() for t in tags if t.strip()]
            before = _tag_names((await current() or {}).get("tags"))
            if replace_tags:
                after = wanted
            elif unreadable:
                raise CommunityCADError(
                    "upstream_unavailable",
                    "Couldn't read the model's tags, and adding to tags that can't be read would "
                    "drop the rest. Nothing was changed. Try again in a moment, or send the full "
                    "list you want with replace_tags=true.",
                )
            else:
                after = _with_tags(before, wanted)
            if len(after) > MAX_TAGS:
                raise CommunityCADError(
                    "invalid_request",
                    f"That would leave {len(after)} tags and a model can have at most {MAX_TAGS}. "
                    "Nothing was changed. Add fewer, or send the full list you want with "
                    "replace_tags=true.",
                )
            kept = {t.casefold() for t in after}
            tag_change = {
                "added": [t for t in after if t.casefold() not in {b.casefold() for b in before}],
                "kept": [t for t in before if t.casefold() in kept],
                "removed": [t for t in before if t.casefold() not in kept],
            }
            if after != before:
                body["tags"] = after

        if visibility == "public" and "license" not in body:
            now = await current()
            if now is not None and not now.get("license_name"):  # unreadable: let the API decide
                raise license_error(r)

        url = settings.model_url(ref)
        # What the page still lacks, after the change. Reported, never enforced: an edit
        # is not the moment to start refusing a page that was already like this.
        now = await current()
        suggested = suggested_for_model({**now, **body} if now else body) if now else []

        if not body:
            return {
                "page_url": url,
                "changed": [],
                **({"tags": tag_change} if tag_change else {}),
                **({"suggested": suggested} if suggested else {}),
                "message": f"Nothing needed changing; the model already reads that way: {url}.",
            }

        data = await api.edit_model(ref, body)
        out = {k: data.get(k) for k in ("id", "uuid", "visibility", "license")}
        out["page_url"] = page(data) or url
        out["changed"] = sorted(body)
        if tag_change:
            out["tags"] = tag_change
        if suggested:
            out["suggested"] = suggested
        note = ""
        if tag_change and tag_change["removed"]:
            note = f" Removed {', '.join(tag_change['removed'])}."
        if "original_author" in body:
            note += LICENSE_LOCK_NOTE
        out["message"] = f"Updated {', '.join(out['changed'])}: {out['page_url']}.{note}"
        return {k: v for k, v in out.items() if v is not None}
