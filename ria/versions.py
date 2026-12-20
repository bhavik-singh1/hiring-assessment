"""Agent versions: each is versions/<name>/config.json (model, voice, prompt).

`final` and other names in versions/aliases.json point at a real version, so
`--version final` always runs a recorded version and call.json says which.
"""
from __future__ import annotations

import json
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
VERSIONS = REPO / "versions"


class VersionNotFound(ValueError):
    pass


def resolve(name: str) -> tuple[str, dict]:
    """(real version name, its config). Follows aliases such as final -> v3."""
    aliases_file = VERSIONS / "aliases.json"
    aliases = json.loads(aliases_file.read_text(encoding="utf-8")) if aliases_file.exists() else {}
    seen = []
    while name in aliases:
        if name in seen:
            raise VersionNotFound(f"alias loop: {' -> '.join(seen + [name])}")
        seen.append(name)
        name = aliases[name]
    path = VERSIONS / name / "config.json"
    if not path.exists():
        raise VersionNotFound(f"no version {name!r} ({path} is missing)")
    cfg = json.loads(path.read_text(encoding="utf-8"))
    for key in ("model", "voice", "prompt_file"):
        if key not in cfg:
            raise VersionNotFound(f"{path} has no {key!r}")
    for f in [cfg["prompt_file"], *cfg.get("appendix_files", [])]:
        if not (REPO / f).exists():
            raise VersionNotFound(f"{path} refers to missing file {f}")
    return name, cfg


def _lead_lines(lead: dict) -> list[str]:
    return [f"- {k}: {v if isinstance(v, str) else json.dumps(v, ensure_ascii=False)}" for k, v in lead.items()]


def lead_dossier(lead: dict) -> str:
    """What verify_caller releases to the model once the caller has shown they know the trip."""
    from . import knowledge

    return "THEIR LEAD (now released):\n" + "\n".join(_lead_lines(lead)) + "\n\nOPTIONS FOR THEM:\n" + knowledge.render_options(lead)


def system_prompt(cfg: dict, lead: dict) -> str:
    """The version's prompt. 'knowledge' versions are a template filled from data/ for this lead;
    older versions are the prompt, then the lead, then pasted data files."""
    if cfg.get("builder") == "knowledge":
        from . import knowledge

        now = knowledge.parse_lead(lead)["now"]
        if knowledge.needs_verification(lead):
            # Anyone can say "I'm Rohan". The model cannot leak what it does not have: only the name and the call time
            # are in the prompt; the rest of the lead and the options come with a successful verify_caller.
            keep = {k: v for k, v in lead.items() if k.lower() in ("customer first name", "call time")}
            lead_text = "\n".join(_lead_lines(keep)) + "\n(The rest of the lead is locked until verify_caller says verified.)"
            options_text = knowledge.render_general()
        else:
            lead_text = "\n".join(_lead_lines(lead)) or "(none given)"
            options_text = knowledge.render_options(lead)
        fill = {"{{NOW}}": now.strftime("%A %d %B %Y, %I:%M %p IST") if now else "unknown (assume the lead's call time)",
                "{{LEAD}}": lead_text, "{{OPTIONS}}": options_text, "{{MONEY}}": knowledge.render_money()}
        text = (REPO / cfg["prompt_file"]).read_text(encoding="utf-8").strip()
        for key, value in fill.items():
            text = text.replace(key, value)
        return text
    parts = [(REPO / cfg["prompt_file"]).read_text(encoding="utf-8").strip()]
    lines = _lead_lines(lead)
    parts.append("## Customer details\n" + ("\n".join(lines) or "(none given)"))
    files = cfg.get("appendix_files", [])
    if files:
        parts.append("## Package information\n\n" + "\n\n".join(
            (REPO / f).read_text(encoding="utf-8").strip() for f in files))
    return "\n\n".join(parts)
