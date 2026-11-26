#!/usr/bin/env python3
"""Generate the man pages from the clap --help output of the binaries.

This runs at package build time (see debian/rules), so that the man pages
document the options of the binaries built with this architecture's cargo
features.

For every debian/man/<program>.include file, runs "<program> --help" (and
"<program> <command> --help" for each subcommand) and writes
<output-dir>/<program>.1. SYNOPSIS, OPTIONS and COMMANDS are generated from
the help output; the hand-written sections (NAME, DESCRIPTION, EXAMPLES, ...)
come from the include file.

The version reported by "<program> --version" must match the upstream
version of the latest debian/changelog entry. Each generated page is checked
with groff and is not written if groff reports any warning.

Usage:
    debian/gen-manpages.py [--bindir DIR] [--output-dir DIR]

If --bindir is not specified, the programs are looked up in $PATH. The
pages are written to target/man/ unless --output-dir is specified.
"""

import argparse
import email.utils
import re
import shutil
import subprocess
import sys
from pathlib import Path

DEBIAN_DIR = Path(__file__).resolve().parent
INCLUDE_DIR = DEBIAN_DIR / "man"

# Sections from the include file that must be present. NAME is placed before
# SYNOPSIS, DESCRIPTION after it; other sections follow the generated ones.
LEADING_SECTIONS = ("NAME", "DESCRIPTION")

# Width at which long parameter syntax strings are wrapped.
SYNTAX_WIDTH = 60


def esc(text):
    """Escape text for use in roff."""
    text = text.replace("\\", "\\e").replace("-", "\\-")
    if text.startswith((".", "'")):
        text = "\\&" + text
    return text


def font(text):
    """Escape text, rendering <PLACEHOLDER> and `code` in italics."""
    out = []
    for part in re.split(r"(<[^<>\s]+>|`[^`]+`)", text):
        if re.fullmatch(r"<[^<>\s]+>|`[^`]+`", part):
            out.append("\\fI" + esc(part[1:-1]) + "\\fR")
        else:
            out.append(esc(part))
    return "".join(out)


def run(cmd):
    """Run a command and return its output without ANSI escapes."""
    out = subprocess.run(cmd, capture_output=True, text=True, check=True).stdout
    return re.sub(r"\x1b\[[0-9;]*m", "", out).replace("\r", "")


def parse_help(text):
    """Parse one clap --help output."""
    lines = text.splitlines()
    doc = {"about": [], "usage": "", "sections": {}}
    i = 0
    while i < len(lines) and not lines[i].startswith("Usage: "):
        if lines[i].strip():
            doc["about"].append(lines[i].strip())
        i += 1
    if i == len(lines):
        sys.exit("error: no 'Usage:' line found in --help output")
    doc["usage"] = lines[i][len("Usage: ") :].strip()

    section = None
    for line in lines[i + 1 :]:
        m = re.fullmatch(r"(\w[\w ]*):", line)
        if m:
            section = m.group(1)
            doc["sections"][section] = []
        elif section:
            doc["sections"][section].append(line)
    for name, body in doc["sections"].items():
        doc["sections"][name] = parse_entries(body)
    return doc


def parse_entries(lines):
    """Parse the entries of an Options/Arguments/Commands section.

    Handles both the short layout ("  --opt <X>  description") and the long
    layout, where the description starts on the line after the entry.
    Returns a list of (header, description lines) tuples.
    """
    entries = []
    for line in lines:
        indent = len(line) - len(line.lstrip())
        if line.strip() and indent <= 6:
            m = re.match(r"\s*(\S.*?)(?:\s{2,}(\S.*))?$", line)
            desc = [m.group(2)] if m.group(2) else []
            entries.append((m.group(1), desc))
        elif entries:
            entries[-1][1].append(line.strip())
    for _, desc in entries:
        while desc and not desc[-1]:
            desc.pop()
    return entries


def wrap_syntax(syntax):
    """Wrap a parameter syntax string at top-level commas."""
    parts, depth, cur = [], 0, ""
    for ch in syntax:
        cur += ch
        if ch in "[<(":
            depth += 1
        elif ch in "]>)":
            depth = max(depth - 1, 0)
        elif ch == "," and depth == 0:
            parts.append(cur)
            cur = ""
    parts.append(cur)

    lines, line = [], ""
    for part in parts:
        if line and len(line) + len(part) > SYNTAX_WIDTH:
            lines.append(line)
            line = ""
        line += part
    lines.append(line)
    return lines


def render_text(text):
    """Render a paragraph, extracting quoted parameter syntax strings."""
    out = []
    m = re.search(r'"([^"]*=[^"]*)"', text)
    if m:
        before = text[: m.start()].strip()
        after = text[m.end() :].lstrip(".,; ").strip()
        if before:
            out.append(font(before))
        out += [".RS", ".nf"]
        out += ["\\fI" + esc(line) + "\\fR" for line in wrap_syntax(m.group(1))]
        out += [".fi", ".RE"]
        if after:
            out += [".IP"] + render_text(after)
        return out

    m = re.search(r"\s*\[default: (.*)\]$", text)
    if m:
        if text[: m.start()]:
            out += [font(text[: m.start()]), ".br"]
        return out + ["Default:", "\\fB" + esc(m.group(1)) + "\\fR"]
    return [font(text)]


def render_description(desc):
    """Render the description of an entry as roff."""
    out = []
    paragraphs, cur = [], []
    for line in desc + [""]:
        if line:
            cur.append(line)
        elif cur:
            paragraphs.append(cur)
            cur = []

    for n, para in enumerate(paragraphs):
        if n:
            out.append(".IP")
        if para[0] == "Possible values:":
            out += ["Possible values:", ".RS"]
            for item in para[1:]:
                m = re.match(r"-\s*([^:]+):\s*(.*)", item)
                if m:
                    out += [".TP", "\\fB" + esc(m.group(1)) + "\\fR", font(m.group(2))]
                elif out[-1] != ".RS":
                    out[-1] += " " + font(item)
            out.append(".RE")
        else:
            # Lines starting with `code` begin a new sentence in clap help
            # texts (e.g. --restore), so keep the line break.
            text = "\n".join(para)
            for n, chunk in enumerate(re.split(r"\n(?=`)", text)):
                if n:
                    out.append(".br")
                out += render_text(chunk.replace("\n", " "))
    return out


def render_header(header):
    """Render an option or argument header, e.g. '-V, --version'."""
    out = []
    for token in re.split(r"(<[^>]+>)", header):
        if token.startswith("<"):
            out.append("\\fI" + esc(token[1:-1]) + "\\fR")
        elif token:
            out.append(
                re.sub(
                    r"(-[-\w]+)",
                    lambda m: "\\fB" + m.group(1).replace("-", "\\-") + "\\fR",
                    token.replace("\\", "\\e"),
                )
            )
    return "".join(out)


def render_entries(entries, skip=()):
    out = []
    for header, desc in entries:
        if header in skip:
            continue
        out += [".TP", render_header(header)]
        out += render_description(desc)
    return out


def render_commands(binary, top):
    """Render the COMMANDS section, running --help for every subcommand."""
    out = []
    for name, desc in top["sections"].get("Commands", []):
        if name == "help":
            continue
        sub = parse_help(run([binary, name, "--help"]))
        args = sub["usage"].split(" ", 2)[2:]
        args = " " + render_header(args[0]) if args else ""
        out += [".TP", "\\fB" + esc(name) + "\\fR" + args]
        out.append(font(" ".join(sub["about"]) or " ".join(desc)))
        details = render_entries(sub["sections"].get("Arguments", []))
        details += render_entries(
            sub["sections"].get("Options", []), skip=("-h, --help",)
        )
        if details:
            out += [".RS"] + details + [".RE"]
    return out


def parse_include(path):
    sections, cur = {}, None
    for line in path.read_text().splitlines():
        m = re.fullmatch(r"\[([A-Z ]+)\]", line)
        if m:
            cur = m.group(1)
            sections[cur] = []
        elif cur is not None:
            sections[cur].append(line)
    for name in LEADING_SECTIONS:
        if name not in sections:
            sys.exit(f"error: {path} has no [{name}] section")
    return sections


def changelog_info():
    """Return (upstream version, date) of the latest debian/changelog entry."""
    text = (DEBIAN_DIR / "changelog").read_text()
    version = re.match(r"\S+ \(([^)]+)\)", text).group(1)
    version = re.sub(r"^\d+:", "", version).rsplit("-", 1)[0]
    # Drop repack suffixes such as "+ds1" or "~rc1".
    version = re.split(r"[+~]", version)[0]
    trailer = re.search(r"^ -- .*?>  (.*)$", text, re.MULTILINE).group(1)
    date = email.utils.parsedate_to_datetime(trailer).strftime("%Y-%m-%d")
    return version, date


def normalize_version(version):
    """Normalize '55.0', 'v55.0.0', ... for comparison."""
    parts = version.lstrip("v").split(".")
    while len(parts) > 1 and parts[-1] == "0":
        parts.pop()
    return ".".join(parts)


def generate(prog, binary, include, version, date):
    reported = run([binary, "--version"]).split()[-1]
    if normalize_version(reported) != normalize_version(version):
        sys.exit(
            f"error: {binary} is version {reported}, but debian/changelog "
            f"is at upstream version {version}"
        )

    top = parse_help(run([binary, "--help"]))
    out = [
        f'.\\" Generated by debian/gen-manpages.py from "{prog} --help"; do not edit.',
        f'.\\" Edit debian/man/{prog}.include instead and regenerate.',
        f'.TH {prog.upper()} 1 "{date}" "{prog} {version}" "User Commands"',
    ]
    out += [".SH NAME"] + include["NAME"]

    usage_prog, _, usage_args = top["usage"].partition(" ")
    out += [".SH SYNOPSIS", ".B " + esc(usage_prog)]
    if usage_args:
        out.append(render_header(usage_args))
    out += [".SH DESCRIPTION"] + include["DESCRIPTION"]

    out.append(".SH OPTIONS")
    out += render_entries(top["sections"].get("Arguments", []))
    out += render_entries(top["sections"].get("Options", []))
    if "Commands" in top["sections"]:
        out += [".SH COMMANDS"] + render_commands(binary, top)

    for name, body in include.items():
        if name not in LEADING_SECTIONS:
            out += [".SH " + name] + body
    return "\n".join(out) + "\n"


def validate(prog, page):
    """Fail if groff reports any warning for the generated page."""
    if not shutil.which("groff"):
        sys.exit("error: groff not found, cannot validate the man pages")
    result = subprocess.run(
        ["groff", "-man", "-ww", "-z"], input=page, capture_output=True, text=True
    )
    if result.returncode or result.stderr:
        sys.exit(f"error: groff reported problems in {prog}.1:\n{result.stderr}")


def main():
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument(
        "--bindir",
        type=Path,
        help="directory containing the programs (default: look up in $PATH)",
    )
    parser.add_argument(
        "--output-dir",
        type=Path,
        default=DEBIAN_DIR.parent / "target" / "man",
        help="directory to write the man pages to (default: target/man)",
    )
    args = parser.parse_args()

    version, date = changelog_info()
    includes = sorted(INCLUDE_DIR.glob("*.include"))
    if not includes:
        sys.exit(f"error: no include files found in {INCLUDE_DIR}")

    args.output_dir.mkdir(parents=True, exist_ok=True)
    for include in includes:
        prog = include.stem
        binary = str(args.bindir / prog) if args.bindir else shutil.which(prog)
        if not binary or not Path(binary).is_file():
            sys.exit(f"error: {prog} not found")
        page = generate(prog, binary, parse_include(include), version, date)
        validate(prog, page)
        output = args.output_dir / f"{prog}.1"
        output.write_text(page)
        print(f"Generated {output} from {binary}")


if __name__ == "__main__":
    main()
