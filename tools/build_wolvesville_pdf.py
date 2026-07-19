#!/usr/bin/env python3
"""Build an English Wolvesville role guide from the Wolvesville Fandom wiki.

The script retrieves role pages through the public MediaWiki API, uses each
page's original role image, extracts the short English role description and
portable-infobox metadata, and creates a readable PDF.
"""

from __future__ import annotations

import html
import io
import json
import os
import re
import sys
import time
from collections import defaultdict
from pathlib import Path
from typing import Any
from urllib.parse import quote

import requests
from bs4 import BeautifulSoup
from PIL import Image as PILImage
from reportlab.lib import colors
from reportlab.lib.enums import TA_CENTER, TA_LEFT
from reportlab.lib.pagesizes import A4
from reportlab.lib.styles import ParagraphStyle, getSampleStyleSheet
from reportlab.lib.units import mm
from reportlab.pdfbase import pdfmetrics
from reportlab.pdfbase.ttfonts import TTFont
from reportlab.platypus import (
    BaseDocTemplate,
    Frame,
    Image,
    KeepTogether,
    NextPageTemplate,
    PageBreak,
    PageTemplate,
    Paragraph,
    Spacer,
    Table,
    TableStyle,
)

API = "https://wolvesville.fandom.com/api.php"
CATEGORY = "Category:Roles"
OUT_DIR = Path("output")
IMG_DIR = OUT_DIR / "role_icons"
PDF_PATH = OUT_DIR / "Wolvesville_Roles_English_Fandom_Icons.pdf"
DATA_PATH = OUT_DIR / "wolvesville_roles_snapshot.json"
USER_AGENT = "WolvesvilleRoleGuide/1.0 (educational reference; contact via GitHub Actions)"

SESSION = requests.Session()
SESSION.headers.update({"User-Agent": USER_AGENT, "Accept-Language": "en-US,en;q=0.9"})


def request_json(params: dict[str, Any], retries: int = 5) -> dict[str, Any]:
    last_error: Exception | None = None
    for attempt in range(retries):
        try:
            response = SESSION.get(API, params=params, timeout=45)
            response.raise_for_status()
            return response.json()
        except Exception as exc:  # noqa: BLE001
            last_error = exc
            time.sleep(1.5 * (attempt + 1))
    raise RuntimeError(f"MediaWiki API request failed: {last_error}")


def category_members() -> list[str]:
    titles: list[str] = []
    cont: dict[str, Any] = {}
    while True:
        params: dict[str, Any] = {
            "action": "query",
            "format": "json",
            "formatversion": 2,
            "list": "categorymembers",
            "cmtitle": CATEGORY,
            "cmnamespace": 0,
            "cmlimit": "max",
        }
        params.update(cont)
        data = request_json(params)
        titles.extend(item["title"] for item in data["query"]["categorymembers"])
        if "continue" not in data:
            break
        cont = data["continue"]
    return sorted(set(titles), key=str.casefold)


def normalize_space(value: str) -> str:
    return re.sub(r"\s+", " ", html.unescape(value)).strip()


def clean_description(text: str, title: str) -> str:
    text = normalize_space(text)
    text = re.sub(r"\[[0-9]+\]", "", text)
    text = re.sub(r"\s+", " ", text).strip()
    if not text:
        return "No short description was available in the page snapshot."

    # Keep the short explanatory part of the page, not update logs or trivia.
    sentences = re.split(r"(?<=[.!?])\s+", text)
    selected: list[str] = []
    for sentence in sentences:
        lowered = sentence.casefold()
        if any(marker in lowered for marker in (
            "this article is",
            "this page is",
            "may refer to",
            "was added in",
            "was introduced in",
            "is an advanced role",
        )) and len(selected) == 0:
            # Introductory classification is allowed, but keep looking for ability text.
            selected.append(sentence)
            continue
        selected.append(sentence)
        if len(" ".join(selected)) >= 170 or len(selected) >= 2:
            break
    result = " ".join(selected)
    if len(result) > 430:
        result = result[:427].rsplit(" ", 1)[0] + "..."
    return result


def parse_page(title: str) -> dict[str, Any]:
    data = request_json({
        "action": "parse",
        "format": "json",
        "formatversion": 2,
        "page": title,
        "prop": "text|displaytitle|categories",
        "redirects": 1,
    })
    parsed = data["parse"]
    soup = BeautifulSoup(parsed.get("text", ""), "html.parser")

    metadata: dict[str, str] = {}
    for block in soup.select("aside.portable-infobox .pi-data"):
        label = block.select_one(".pi-data-label")
        value = block.select_one(".pi-data-value")
        if label and value:
            key = normalize_space(label.get_text(" ", strip=True)).casefold()
            val = normalize_space(value.get_text(" ", strip=True))
            if key and val:
                metadata[key] = val

    image_url = None
    image = soup.select_one("aside.portable-infobox img")
    if image:
        image_url = image.get("data-src") or image.get("src")
        if image_url and image_url.startswith("//"):
            image_url = "https:" + image_url

    paragraphs: list[str] = []
    content_root = soup.select_one(".mw-parser-output") or soup
    for p in content_root.find_all("p", recursive=False):
        txt = normalize_space(p.get_text(" ", strip=True))
        if len(txt) >= 35:
            paragraphs.append(txt)
    if not paragraphs:
        for p in content_root.find_all("p"):
            txt = normalize_space(p.get_text(" ", strip=True))
            if len(txt) >= 35:
                paragraphs.append(txt)

    description = clean_description(paragraphs[0] if paragraphs else "", title)

    # Fandom pages often put the concise in-game wording in an infobox field.
    for key in ("description", "ability", "abilities", "role description"):
        if key in metadata and len(metadata[key]) >= 20:
            description = clean_description(metadata[key], title)
            break

    categories = [item.get("category", "") for item in parsed.get("categories", [])]
    return {
        "title": normalize_space(BeautifulSoup(parsed.get("displaytitle", title), "html.parser").get_text()),
        "page_title": title,
        "url": f"https://wolvesville.fandom.com/wiki/{quote(title.replace(' ', '_'))}",
        "description": description,
        "metadata": metadata,
        "categories": categories,
        "image_url": image_url,
    }


def safe_filename(title: str) -> str:
    return re.sub(r"[^a-z0-9]+", "_", title.casefold()).strip("_") or "role"


def download_icon(role: dict[str, Any]) -> Path | None:
    url = role.get("image_url")
    if not url:
        return None
    target = IMG_DIR / f"{safe_filename(role['title'])}.png"
    try:
        response = SESSION.get(url, timeout=45)
        response.raise_for_status()
        with PILImage.open(io.BytesIO(response.content)) as im:
            im = im.convert("RGBA")
            im.thumbnail((320, 320), PILImage.Resampling.LANCZOS)
            canvas = PILImage.new("RGBA", (320, 320), (255, 255, 255, 0))
            x = (320 - im.width) // 2
            y = (320 - im.height) // 2
            canvas.alpha_composite(im, (x, y))
            canvas.save(target, "PNG", optimize=True)
        return target
    except Exception as exc:  # noqa: BLE001
        print(f"WARN: could not download icon for {role['title']}: {exc}", file=sys.stderr)
        return None


def pick(metadata: dict[str, str], *keys: str) -> str:
    for key in keys:
        if key in metadata and metadata[key]:
            return metadata[key]
    return ""


def group_name(role: dict[str, Any]) -> str:
    md = role["metadata"]
    team = pick(md, "team", "alignment", "faction").casefold()
    cats = " ".join(role["categories"]).casefold()
    joined = f"{team} {cats}"
    if "random" in joined:
        return "Random role selectors"
    if "teamless" in joined:
        return "Teamless"
    if "solo voting" in joined or any(x in role["title"].casefold() for x in ("fool", "headhunter", "anarchist")):
        return "Solo Voting"
    if "werewolf" in joined or "werewolves" in joined or "wolf team" in joined:
        return "Werewolves"
    if "village" in joined or "villager" in joined:
        return "Village"
    if "solo" in joined or "killer" in joined or "bandit" in joined or "zombie" in joined or "sect" in joined:
        return "Solo and third factions"
    return "Other / special roles"


def register_fonts() -> tuple[str, str]:
    regular_candidates = [
        "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
        "/usr/share/fonts/truetype/liberation2/LiberationSans-Regular.ttf",
    ]
    bold_candidates = [
        "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
        "/usr/share/fonts/truetype/liberation2/LiberationSans-Bold.ttf",
    ]
    regular = next((p for p in regular_candidates if Path(p).exists()), None)
    bold = next((p for p in bold_candidates if Path(p).exists()), None)
    if regular and bold:
        pdfmetrics.registerFont(TTFont("GuideSans", regular))
        pdfmetrics.registerFont(TTFont("GuideSans-Bold", bold))
        return "GuideSans", "GuideSans-Bold"
    return "Helvetica", "Helvetica-Bold"


def build_pdf(roles: list[dict[str, Any]]) -> None:
    font, bold = register_fonts()
    page_w, page_h = A4
    margin = 13 * mm
    gap = 7 * mm
    frame_w = (page_w - 2 * margin - gap) / 2
    frame_h = page_h - 24 * mm

    styles = getSampleStyleSheet()
    styles.add(ParagraphStyle(
        name="GuideTitle", parent=styles["Title"], fontName=bold, fontSize=25,
        leading=29, alignment=TA_CENTER, textColor=colors.HexColor("#203A43"), spaceAfter=8,
    ))
    styles.add(ParagraphStyle(
        name="GuideSubtitle", parent=styles["BodyText"], fontName=font, fontSize=10.2,
        leading=14, alignment=TA_CENTER, textColor=colors.HexColor("#455A64"), spaceAfter=12,
    ))
    styles.add(ParagraphStyle(
        name="Section", parent=styles["Heading1"], fontName=bold, fontSize=16,
        leading=19, textColor=colors.HexColor("#264653"), spaceBefore=4, spaceAfter=7,
    ))
    styles.add(ParagraphStyle(
        name="RoleName", parent=styles["Heading3"], fontName=bold, fontSize=9.5,
        leading=11.5, textColor=colors.HexColor("#17252A"), spaceAfter=1,
    ))
    styles.add(ParagraphStyle(
        name="Meta", parent=styles["BodyText"], fontName=font, fontSize=6.8,
        leading=8.2, textColor=colors.HexColor("#607D8B"), spaceAfter=2,
    ))
    styles.add(ParagraphStyle(
        name="Description", parent=styles["BodyText"], fontName=font, fontSize=7.6,
        leading=9.5, textColor=colors.HexColor("#263238"), alignment=TA_LEFT,
    ))
    styles.add(ParagraphStyle(
        name="Small", parent=styles["BodyText"], fontName=font, fontSize=7.5,
        leading=10, textColor=colors.HexColor("#455A64"),
    ))

    def footer(canvas, doc):
        canvas.saveState()
        canvas.setFont(font, 7)
        canvas.setFillColor(colors.HexColor("#607D8B"))
        canvas.drawString(margin, 7 * mm, "Wolvesville role guide - Fandom snapshot")
        canvas.drawRightString(page_w - margin, 7 * mm, f"Page {doc.page}")
        canvas.restoreState()

    cover_frame = Frame(margin, 16 * mm, page_w - 2 * margin, page_h - 29 * mm, id="cover")
    left = Frame(margin, 12 * mm, frame_w, frame_h, id="left", leftPadding=0, rightPadding=0)
    right = Frame(margin + frame_w + gap, 12 * mm, frame_w, frame_h, id="right", leftPadding=0, rightPadding=0)

    doc = BaseDocTemplate(
        str(PDF_PATH), pagesize=A4, leftMargin=margin, rightMargin=margin,
        topMargin=12 * mm, bottomMargin=12 * mm,
        title="Wolvesville Roles - English Fandom Guide",
        author="Generated from Wolvesville Wiki/Fandom pages",
    )
    doc.addPageTemplates([
        PageTemplate(id="Cover", frames=[cover_frame], onPage=footer),
        PageTemplate(id="TwoColumn", frames=[left, right], onPage=footer),
    ])

    story: list[Any] = [
        Spacer(1, 24 * mm),
        Paragraph("Wolvesville Roles", styles["GuideTitle"]),
        Paragraph("English descriptions and original role icons", styles["GuideSubtitle"]),
        Spacer(1, 8 * mm),
        Paragraph(
            f"This reference contains <b>{len(roles)} role pages</b> retrieved from the English Wolvesville Wiki/Fandom. "
            "Each entry uses the role image displayed on its Fandom page and a short English description taken from that page's role summary or introductory text.",
            styles["GuideSubtitle"],
        ),
        Spacer(1, 8 * mm),
        Paragraph(
            "The wiki includes standard online roles, Classic roles, seasonal and event roles, removed or test roles, and random-role selectors. "
            "Availability and mechanics may change as the game and wiki are updated.",
            styles["GuideSubtitle"],
        ),
        Spacer(1, 18 * mm),
        Paragraph(
            "Source and attribution: Wolvesville Wiki/Fandom, accessed automatically on the build date. "
            "Community wiki text is attributed under its applicable CC BY-SA terms; game artwork and role icons remain the property of their respective rights holders. "
            "This is an unofficial educational reference.",
            styles["Small"],
        ),
        NextPageTemplate("TwoColumn"),
        PageBreak(),
    ]

    grouped: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for role in roles:
        grouped[group_name(role)].append(role)
    order = [
        "Village", "Werewolves", "Solo and third factions", "Solo Voting",
        "Teamless", "Random role selectors", "Other / special roles",
    ]

    for group in order:
        entries = sorted(grouped.get(group, []), key=lambda item: item["title"].casefold())
        if not entries:
            continue
        story.append(Paragraph(f"{group} ({len(entries)})", styles["Section"]))
        for role in entries:
            md = role["metadata"]
            meta_parts: list[str] = []
            team = pick(md, "team", "alignment", "faction")
            aura = pick(md, "aura")
            status = pick(md, "status", "availability", "game mode")
            if team:
                meta_parts.append(f"Team: {team}")
            if aura:
                meta_parts.append(f"Aura: {aura}")
            if status:
                meta_parts.append(status)
            if not meta_parts:
                useful_cats = [c for c in role["categories"] if c not in ("Roles",)][:2]
                meta_parts.extend(useful_cats)

            text_flow: list[Any] = [
                Paragraph(html.escape(role["title"]), styles["RoleName"]),
            ]
            if meta_parts:
                text_flow.append(Paragraph(html.escape(" | ".join(meta_parts)), styles["Meta"]))
            text_flow.append(Paragraph(html.escape(role["description"]), styles["Description"]))

            icon_path = role.get("icon_path")
            if icon_path and Path(icon_path).exists():
                icon = Image(str(icon_path), width=18 * mm, height=18 * mm)
            else:
                icon = Table([[Paragraph("?", ParagraphStyle(
                    "MissingIcon", fontName=bold, fontSize=17, alignment=TA_CENTER,
                    textColor=colors.HexColor("#90A4AE"),
                ))]], colWidths=[18 * mm], rowHeights=[18 * mm])
                icon.setStyle(TableStyle([
                    ("BOX", (0, 0), (-1, -1), 0.6, colors.HexColor("#CFD8DC")),
                    ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
                    ("BACKGROUND", (0, 0), (-1, -1), colors.HexColor("#FAFAFA")),
                ]))

            card = Table(
                [[icon, text_flow]],
                colWidths=[20 * mm, frame_w - 22 * mm],
                hAlign="LEFT",
            )
            card.setStyle(TableStyle([
                ("VALIGN", (0, 0), (-1, -1), "TOP"),
                ("LEFTPADDING", (0, 0), (-1, -1), 2.5),
                ("RIGHTPADDING", (0, 0), (-1, -1), 3.5),
                ("TOPPADDING", (0, 0), (-1, -1), 4),
                ("BOTTOMPADDING", (0, 0), (-1, -1), 4),
                ("BOX", (0, 0), (-1, -1), 0.35, colors.HexColor("#CFD8DC")),
                ("BACKGROUND", (0, 0), (-1, -1), colors.white),
            ]))
            story.append(KeepTogether([card, Spacer(1, 2.2 * mm)]))
        story.append(Spacer(1, 4 * mm))

    doc.build(story)


def main() -> None:
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    IMG_DIR.mkdir(parents=True, exist_ok=True)

    titles = category_members()
    print(f"Found {len(titles)} role pages in {CATEGORY}")
    roles: list[dict[str, Any]] = []
    for index, title in enumerate(titles, start=1):
        print(f"[{index:03d}/{len(titles):03d}] {title}")
        try:
            role = parse_page(title)
        except Exception as exc:  # noqa: BLE001
            print(f"WARN: failed to parse {title}: {exc}", file=sys.stderr)
            role = {
                "title": title,
                "page_title": title,
                "url": f"https://wolvesville.fandom.com/wiki/{quote(title.replace(' ', '_'))}",
                "description": "The page could not be parsed during this snapshot build.",
                "metadata": {},
                "categories": [],
                "image_url": None,
            }
        icon = download_icon(role)
        role["icon_path"] = str(icon) if icon else None
        roles.append(role)
        time.sleep(0.08)

    DATA_PATH.write_text(json.dumps(roles, indent=2, ensure_ascii=False), encoding="utf-8")
    build_pdf(roles)

    missing = [r["title"] for r in roles if not r.get("icon_path")]
    print(f"Built {PDF_PATH} ({PDF_PATH.stat().st_size} bytes)")
    print(f"Roles: {len(roles)}; missing icons: {len(missing)}")
    if missing:
        print("Missing icons: " + ", ".join(missing), file=sys.stderr)
    if len(roles) < 140:
        raise SystemExit(f"Unexpectedly low role count: {len(roles)}")


if __name__ == "__main__":
    main()
