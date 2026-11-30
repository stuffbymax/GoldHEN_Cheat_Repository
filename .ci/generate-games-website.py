#!/usr/bin/env python3
"""Generate a standalone searchable website from GAMES.md."""

import argparse
import json
import re
import time
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Dict, List, Tuple
from urllib.error import URLError
from urllib.parse import urlencode
from urllib.request import Request, urlopen


Game = Tuple[str, str, str, str, str]
CheatData = Dict[str, Dict[str, object]]
GAME_LINE_RE = re.compile(
    r"^- \*\*(.*?)\*\* - `([^`]+)` - version `([^`]+)` - `([^`]+)`"
    r"(?: - `([^`]+)`)?$"
)


def parse_args() -> argparse.Namespace:
    script_root = Path(__file__).resolve().parent.parent
    parser = argparse.ArgumentParser(
        description="Generate a standalone searchable website from GAMES.md."
    )
    parser.add_argument(
        "--root",
        type=Path,
        default=script_root,
        help="Repository root containing GAMES.md and the website template.",
    )
    parser.add_argument(
        "--output",
        type=Path,
        default=None,
        help="Output HTML path. Defaults to <root>/index.html.",
    )
    return parser.parse_args()


def read_games(markdown_path: Path) -> List[Game]:
    games = []
    for line_number, line in enumerate(
        markdown_path.read_text(encoding="utf-8").splitlines(), start=1
    ):
        if not line.startswith("- **"):
            continue
        match = GAME_LINE_RE.fullmatch(line)
        if not match:
            raise RuntimeError(
                f"Unrecognized game entry at {markdown_path}:{line_number}"
            )
        name, title_id, version, file_type, process = match.groups()
        games.append((name, title_id, version, file_type, process or "eboot.bin"))
    return games


def game_key(title_id: str, version: str, process: str) -> str:
    return "|".join((title_id.upper(), version, process.casefold()))


def read_xml(path: Path) -> ET.Element:
    xml_data = path.read_bytes()
    try:
        return ET.fromstring(xml_data)
    except ET.ParseError as error:
        if xml_data.startswith((b"\xff\xfe", b"\xfe\xff")) or b"\x00" in xml_data[:128]:
            raise RuntimeError(f"Could not read {path}: {error}") from error

        declaration_end = xml_data.find(b"?>")
        declaration = xml_data[:declaration_end] if declaration_end >= 0 else b""
        encoding = re.search(rb"(\bencoding\s*=\s*)(['\"])utf-16\2", declaration, re.IGNORECASE)
        if not encoding:
            raise RuntimeError(f"Could not read {path}: {error}") from error

        corrected_data = (
            xml_data[:encoding.start()]
            + re.sub(rb"utf-16", b"utf-8", encoding.group(0), flags=re.IGNORECASE)
            + xml_data[encoding.end():]
        )
        try:
            return ET.fromstring(corrected_data)
        except ET.ParseError as corrected_error:
            raise RuntimeError(f"Could not read {path}: {corrected_error}") from corrected_error


def read_cheats(root: Path, games: List[Game]) -> CheatData:
    cheats: CheatData = {}

    def entry_for(title_id: str, version: str, process: str) -> Dict[str, object]:
        key = game_key(title_id, version, process or "eboot.bin")
        return cheats.setdefault(key, {"formats": set(), "cheats": {}})

    for _, title_id, version, file_type, process in games:
        entry_for(title_id, version, process)["formats"].add(file_type)

    for path in sorted(root.rglob("*.json")):
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as error:
            raise RuntimeError(f"Could not read {path}: {error}") from error
        if not isinstance(data, dict):
            continue

        title_id = data.get("id")
        version = data.get("version")
        process = data.get("process", "eboot.bin")
        mods = data.get("mods", [])
        if not all(isinstance(value, str) and value for value in (title_id, version)):
            continue
        if not isinstance(process, str) or not isinstance(mods, list):
            continue

        entry = entry_for(title_id, version, process)
        for mod in mods:
            if isinstance(mod, dict) and isinstance(mod.get("name"), str):
                entry["cheats"].setdefault(mod["name"], set()).add("JSON")

    for path in sorted(root.rglob("*.mc4.xml")):
        try:
            trainer = read_xml(path)
        except OSError as error:
            raise RuntimeError(f"Could not read {path}: {error}") from error

        attributes = trainer.attrib
        title_id = attributes.get("Cusa")
        version = attributes.get("Version")
        if not title_id or not version:
            continue
        process = attributes.get("Process", "eboot.bin")
        entry = entry_for(title_id, version, process)
        for cheat in trainer.iter("Cheat"):
            name = cheat.get("Text")
            if name:
                entry["cheats"].setdefault(name, set()).add("MC4")

    return cheats


def serialize_cheats(cheats: CheatData) -> Dict[str, object]:
    serialized = {}
    for key, entry in cheats.items():
        serialized[key] = {
            "formats": sorted(entry["formats"]),
            "cheats": [
                {"name": name, "formats": sorted(formats)}
                for name, formats in sorted(entry["cheats"].items())
            ],
        }
    return serialized


def wikipedia_title_key(title: str) -> str:
    return " ".join(title.replace("_", " ").split()).casefold()


def query_wikipedia(parameters: Dict[str, str], context: str) -> Dict[str, object]:
    request_parameters = {
        "format": "json",
        **parameters,
    }
    request = Request(
        f"https://en.wikipedia.org/w/api.php?{urlencode(request_parameters)}",
        headers={
            "User-Agent": (
                "GoldHEN-Cheat-Catalog/1.0 "
                "(https://github.com/stuffbymax/GoldHEN_Cheat_Repository)"
            )
        },
    )
    try:
        with urlopen(request, timeout=30) as response:
            data = json.load(response)
    except (URLError, TimeoutError) as error:
        raise RuntimeError(f"Could not query Wikipedia for {context}: {error}") from error
    if "error" in data:
        raise RuntimeError(f"Wikipedia API error for {context}: {data['error']}")
    return data


def choose_cover_image(game_name: str, file_titles: List[str]) -> str:
    game_key = re.sub(r"[^a-z0-9]", "", game_name.casefold())
    cover_words = {"box", "boxart", "cover", "front", "poster"}
    excluded_words = {"icon", "logo", "screenshot", "symbol"}
    supported_extensions = {".gif", ".jpeg", ".jpg", ".png", ".webp"}
    ranked_files = []

    for file_title in file_titles:
        file_name = file_title.partition(":")[2]
        stem = Path(file_name).stem
        if Path(file_name).suffix.casefold() not in supported_extensions:
            continue

        normalized_stem = re.sub(r"[^a-z0-9]", "", stem.casefold())
        words = set(re.findall(r"[a-z0-9]+", stem.casefold()))
        score = 0
        if game_key and game_key in normalized_stem:
            score += 80
        if words & cover_words or "boxart" in normalized_stem:
            score += 100
        if words & excluded_words:
            score -= 100
        ranked_files.append((score, file_title))

    if not ranked_files:
        return ""
    score, file_title = max(ranked_files)
    return file_title if score >= 60 else ""


def read_wikipedia_images(names: List[str]) -> Dict[str, Dict[str, str]]:
    images = {}
    unique_names = sorted(set(names), key=str.casefold)
    names_with_separator = [name for name in unique_names if "|" in name]
    query_names = [name for name in unique_names if "|" not in name]
    selected_files: Dict[str, List[str]] = {}

    for offset in range(0, len(query_names), 50):
        batch = query_names[offset:offset + 50]
        parameters = {
            "action": "query",
            "prop": "images",
            "imlimit": "max",
            "redirects": "1",
            "titles": "|".join(batch),
        }
        page_data = {}
        aliases = {}
        while True:
            data = query_wikipedia(parameters, f"titles starting with {batch[0]!r}")
            query = data.get("query", {})
            aliases.update(
                {
                    wikipedia_title_key(item["from"]): wikipedia_title_key(item["to"])
                    for item in [*query.get("normalized", []), *query.get("redirects", [])]
                }
            )
            for page in query.get("pages", {}).values():
                if "title" in page:
                    key = wikipedia_title_key(page["title"])
                    page_data.setdefault(key, {"title": page["title"], "images": []})
                    page_data[key]["images"].extend(
                        image["title"] for image in page.get("images", [])
                    )

            continuation = data.get("continue")
            if not continuation:
                break
            parameters.update(continuation)

        for name in batch:
            title_key = wikipedia_title_key(name)
            resolved_key = aliases.get(title_key, title_key)
            page = page_data.get(resolved_key) or page_data.get(title_key)
            if page:
                file_title = choose_cover_image(name, page["images"])
                if file_title:
                    selected_files.setdefault(file_title, []).append(name)

        if offset + 50 < len(query_names):
            time.sleep(0.1)

    for name in names_with_separator:
        search_data = query_wikipedia(
            {
                "action": "query",
                "generator": "search",
                "gsrsearch": name.replace("|", " "),
                "gsrlimit": "10",
                "prop": "images",
                "imlimit": "max",
            },
            f"searching for {name!r}",
        )
        pages = sorted(
            search_data.get("query", {}).get("pages", {}).values(),
            key=lambda page: page.get("index", 0),
        )
        for page in pages:
            file_title = choose_cover_image(
                name,
                [image["title"] for image in page.get("images", [])],
            )
            if file_title:
                selected_files.setdefault(file_title, []).append(name)
                break

    file_titles = list(selected_files)
    for file_offset in range(0, len(file_titles), 50):
        file_batch = file_titles[file_offset:file_offset + 50]
        image_data = query_wikipedia(
            {
                "action": "query",
                "prop": "imageinfo",
                "iiprop": "url",
                "iiurlwidth": "640",
                "titles": "|".join(file_batch),
            },
            f"image files for {file_batch[0]!r}",
        )
        for page in image_data.get("query", {}).get("pages", {}).values():
            image_info = (page.get("imageinfo") or [{}])[0]
            names_for_file = selected_files.get(page.get("title", ""))
            image_url = image_info.get("thumburl") or image_info.get("url")
            source_url = image_info.get("descriptionurl")
            if names_for_file and image_url and source_url:
                for name in names_for_file:
                    images[name] = {
                        "image": image_url,
                        "title": page["title"],
                        "url": source_url,
                    }

    if names_with_separator:
        time.sleep(0.1)

    return images


def main() -> None:
    args = parse_args()
    root = args.root.resolve()
    markdown_path = root / "GAMES.md"
    template_path = root / ".ci" / "game-catalog-template.html"
    output_path = (args.output or root / "index.html").resolve()

    games = read_games(markdown_path)
    cheats = serialize_cheats(read_cheats(root, games))
    artwork = read_wikipedia_images([game[0] for game in games])
    template = template_path.read_text(encoding="utf-8")
    placeholder = "__GAME_DATA__"
    if template.count(placeholder) != 1:
        raise RuntimeError(f"Expected exactly one {placeholder} in {template_path}")
    cheat_placeholder = "__CHEAT_DATA__"
    if template.count(cheat_placeholder) != 1:
        raise RuntimeError(f"Expected exactly one {cheat_placeholder} in {template_path}")

    games_with_artwork = [(*game, artwork.get(game[0])) for game in games]
    game_data = json.dumps(games_with_artwork, ensure_ascii=False).replace("<", "\\u003c")
    cheat_data = json.dumps(cheats, ensure_ascii=False).replace("<", "\\u003c")
    output_path.write_text(
        template.replace(placeholder, game_data).replace(cheat_placeholder, cheat_data),
        encoding="utf-8",
    )
    print(f"Wrote {output_path} with {len(games)} game/version entries.")
    print(
        f"Found Wikipedia images for {len(artwork)} of "
        f"{len({game[0] for game in games})} unique game titles."
    )


if __name__ == "__main__":
    main()
