#!/usr/bin/env python3
"""Telegram HTML decoder bot (static-only; uploaded JavaScript is never executed).

Paste the BotFather token into BOT_TOKEN below. ZIP uploads are processed in
memory with limits; JavaScript in uploaded documents is never executed.
"""

from __future__ import annotations

import asyncio
import base64
import html
import io
import logging
import re
import stat
import zipfile
from dataclasses import dataclass, field
from typing import Optional

from telegram import InputFile, Update
from telegram.constants import ChatAction
from telegram.ext import (
    Application,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    filters,
)

MAX_FILE_BYTES = 10 * 1024 * 1024
MAX_ZIP_FILES = 20
MAX_ZIP_MEMBER_BYTES = 5 * 1024 * 1024
MAX_ZIP_TOTAL_BYTES = 20 * 1024 * 1024
MAX_ZIP_RATIO = 100
MAX_LAYERS = 8
B64_ALPHABET = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789+/"
# Paste your BotFather token between the quotes. Do not send it in chat or
# commit/share this file while it contains a real token.
BOT_TOKEN = "9270134395:AAH9TPdbl8UP8V_wXODTfhmh5wgYjMoLWhk"

logging.basicConfig(
    format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    level=logging.INFO,
)
logger = logging.getLogger("html-decoder-bot")


@dataclass
class DecodeResult:
    original: str
    decoded_html: str
    scripts: list[str] = field(default_factory=list)
    steps: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    partial: bool = False


def _parse_js_string(source: str, start: int) -> Optional[tuple[str, int]]:
    """Parse one quoted JavaScript string literal without executing JavaScript."""
    if start >= len(source) or source[start] not in ("'", '"'):
        return None
    quote = source[start]
    i = start + 1
    out: list[str] = []
    while i < len(source):
        char = source[i]
        if char == quote:
            return "".join(out), i + 1
        if char == "\\" and i + 1 < len(source):
            nxt = source[i + 1]
            escapes = {"n": "\n", "r": "\r", "t": "\t", "b": "\b", "f": "\f"}
            if nxt in escapes:
                out.append(escapes[nxt])
                i += 2
                continue
            if nxt == "\n":
                i += 2
                continue
            if nxt == "\r":
                i += 3 if source[i + 2:i + 3] == "\n" else 2
                continue
            if nxt == "x" and re.match(r"[0-9a-fA-F]{2}", source[i + 2:i + 4]):
                out.append(chr(int(source[i + 2:i + 4], 16)))
                i += 4
                continue
            if nxt == "u":
                if i + 2 < len(source) and source[i + 2] == "{":
                    close = source.find("}", i + 3)
                    if close < 0:
                        return None
                    digits = source[i + 3:close]
                    if not re.fullmatch(r"[0-9a-fA-F]{1,6}", digits):
                        return None
                    codepoint = int(digits, 16)
                    if codepoint > 0x10FFFF:
                        return None
                    out.append(chr(codepoint))
                    i = close + 1
                    continue
                digits = source[i + 2:i + 6]
                if not re.fullmatch(r"[0-9a-fA-F]{4}", digits):
                    return None
                codepoint = int(digits, 16)
                i += 6
                # Combine escaped UTF-16 surrogate pairs into one Python code point.
                if 0xD800 <= codepoint <= 0xDBFF and source[i:i + 2] == "\\u":
                    low_digits = source[i + 2:i + 6]
                    if re.fullmatch(r"[0-9a-fA-F]{4}", low_digits):
                        low = int(low_digits, 16)
                        if 0xDC00 <= low <= 0xDFFF:
                            codepoint = 0x10000 + ((codepoint - 0xD800) << 10) + (low - 0xDC00)
                            i += 6
                out.append(chr(codepoint))
                continue
            if nxt in ("\\", "'", '"'):
                out.append(nxt)
                i += 2
                continue
            # Unknown JS escapes are handled conservatively as the escaped char.
            out.append(nxt)
            i += 2
            continue
        out.append(char)
        i += 1
    return None


def _quoted_value(source: str, name: str) -> Optional[str]:
    """Read a quoted JS assignment without eval/JS execution."""
    start = _assignment_start(source, name)
    if start is None:
        return None
    literal = _parse_js_string(source, start + len(source[start:]) - len(source[start:].lstrip()))
    return literal[0] if literal else None


def _assignment_start(source: str, name: str) -> Optional[int]:
    match = re.search(rf"\b{re.escape(name)}\s*=\s*", source)
    return match.end() if match else None


def _number(source: str, name: str) -> Optional[int]:
    start = _assignment_start(source, name)
    if start is None:
        return None
    match = re.match(r"\s*(-?\d+)\b", source[start:])
    return int(match.group(1)) if match else None


def _string_array(source: str, name: str) -> Optional[list[str]]:
    start = _assignment_start(source, name)
    if start is None:
        return None
    cursor = start + len(source[start:]) - len(source[start:].lstrip())
    if cursor >= len(source) or source[cursor] != "[":
        return None
    cursor += 1
    values: list[str] = []
    while cursor < len(source):
        while cursor < len(source) and source[cursor].isspace():
            cursor += 1
        if cursor < len(source) and source[cursor] == "]":
            return values
        parsed = _parse_js_string(source, cursor)
        if parsed is None:
            return None
        value, cursor = parsed
        values.append(value)
        while cursor < len(source) and source[cursor].isspace():
            cursor += 1
        if cursor < len(source) and source[cursor] == ",":
            cursor += 1
            continue
        if cursor < len(source) and source[cursor] == "]":
            return values
        return None
    return None


def _integer_array(source: str, name: str) -> Optional[list[int]]:
    start = _assignment_start(source, name)
    if start is None:
        return None
    match = re.match(r"\s*\[([\s\S]*?)\]", source[start:])
    if not match:
        return None
    body = match.group(1).strip()
    if not body:
        return []
    if not re.fullmatch(r"\s*\d+(?:\s*,\s*\d+)*\s*,?\s*", body):
        return None
    values = [int(item) for item in re.findall(r"\d+", body)]
    return values if all(0 <= value <= 255 for value in values) else None


def _decode_emoji_layer(source: str) -> Optional[str]:
    if not all(_assignment_start(source, key) is not None for key in ("_emjList", "_pData", "_sA", "_sB", "_sC")):
        return None
    alphabet = _string_array(source, "_emjList")
    payload = _quoted_value(source, "_pData")
    seed_a, seed_b, seed_c = (_number(source, key) for key in ("_sA", "_sB", "_sC"))
    if alphabet is None or len(alphabet) < 64 or payload is None or None in (seed_a, seed_b, seed_c):
        return None

    mapping = {symbol: B64_ALPHABET[i] for i, symbol in enumerate(alphabet[:64]) if symbol}
    symbols = sorted(mapping, key=len, reverse=True)
    mapped: list[str] = []
    i = 0
    while i < len(payload):
        if payload[i].isspace():
            i += 1
            continue
        if payload[i] == "•":
            mapped.append("=")
            i += 1
            continue
        found = next((symbol for symbol in symbols if payload.startswith(symbol, i)), None)
        if found:
            mapped.append(mapping[found])
            i += len(found)
            continue
        if payload[i] in B64_ALPHABET + "=":
            mapped.append(payload[i])
            i += 1
            continue
        return None

    encoded = "".join(mapped)
    try:
        raw = base64.b64decode(encoded, validate=True)
    except (ValueError, base64.binascii.Error):
        return None

    cur_a, cur_b = seed_a & 255, seed_b & 255
    decoded = bytearray()
    for index, item in enumerate(raw):
        value = item ^ (index & 255)
        value = (value - cur_b + 256) & 255
        value ^= cur_a
        decoded.append(value)
        cur_a = (cur_a * 3 + seed_c) & 255
        cur_b = (cur_b + 19) & 255
    return decoded.decode("utf-8", errors="replace")


def _decode_byte_array_layer(source: str) -> Optional[str]:
    compact = re.sub(r"\s+", "", source)
    if not re.search(r"_?v=_?b\[i\]\^_?k", compact):
        return None
    recurrence = re.search(r"_?k=\(_?k\+_?s\+\(_?v&(\d+)\)\)&255", compact)
    if not recurrence:
        return None
    mask = int(recurrence.group(1))
    if mask not in (7, 15):
        return None
    key, step = _number(source, "_k"), _number(source, "_s")
    values = _integer_array(source, "_b")
    if key is None or step is None or values is None:
        return None

    current_key = key & 255
    decoded = bytearray()
    for item in values:
        value = item ^ current_key
        decoded.append(value)
        current_key = (current_key + step + (value & mask)) & 255
    return decoded.decode("utf-8", errors="replace")


def _decode_layers(source: str) -> tuple[str, list[str], bool]:
    current = source
    labels: list[str] = []
    for _ in range(MAX_LAYERS):
        decoded = _decode_emoji_layer(current)
        if decoded is not None:
            current = decoded
            labels.append("emoji/Base64 byte transform")
            continue
        decoded = _decode_byte_array_layer(current)
        if decoded is not None:
            mask_match = re.search(r"_?k=\(_?k\+_?s\+\(_?v&(\d+)\)\)&255", re.sub(r"\s+", "", current))
            mask = mask_match.group(1) if mask_match else "?"
            current = decoded
            labels.append(f"byte-array recurrence (v & {mask})")
            continue
        return current, labels, False
    # Additional layers, if present, are intentionally left undecoded.
    still_wrapped = _decode_emoji_layer(current) is not None or _decode_byte_array_layer(current) is not None
    return current, labels, still_wrapped


def _has_external_url(source: str) -> bool:
    return bool(re.search(r"\b(?:https?|ftp)://|(?:^|[\s\"'=(])//[A-Za-z0-9.-]+\.[A-Za-z]{2,}", source, re.I))


def decode_html_source(source: str) -> DecodeResult:
    """Decode supported source wrappers, never running input JavaScript."""
    warnings: list[str] = []
    if _has_external_url(source):
        warnings.append("External URLs may be present. The bot did not contact them.")

    current = source
    steps: list[str] = []
    partial = False
    # A supported emoji wrapper can contain the complete HTML document.
    for _ in range(MAX_LAYERS):
        decoded = _decode_emoji_layer(current)
        if decoded is None:
            break
        current = decoded
        steps.append("emoji/Base64 byte transform")
    else:
        if _decode_emoji_layer(current) is not None:
            partial = True

    if steps and not re.search(r"<!doctype\s+html|<html\b|<(?:head|body)\b", current, re.I):
        warnings.append("Decoded payload did not look like HTML; original source was kept to avoid corrupted output.")
        current = source
        steps.clear()
        partial = True

    if current != source and _has_external_url(current):
        warnings.append("Decoded HTML contains external URLs; they were not contacted.")

    scripts: list[str] = []
    script_pattern = re.compile(r"<script\b([^>]*)>([\s\S]*?)</script\s*>", re.I)

    def make_script_inert(match: re.Match[str]) -> str:
        nonlocal partial
        attributes, body = match.group(1), match.group(2)
        if re.search(r"\bsrc\s*=", attributes, re.I):
            warnings.append("External script reference was not fetched and is shown inert.")
            readable = body
        else:
            readable, labels, too_many = _decode_layers(body)
            steps.extend(labels)
            if labels:
                scripts.append(readable)
            elif body.strip():
                warnings.append("Inline script was not recognized; it is shown as inert text.")
                if re.search(r"\b(?:atob|crypto|encrypted|obfuscat(?:e|ed|ion))\b|_pData|_emjList", body, re.I):
                    partial = True
            if too_many:
                partial = True
                warnings.append("Stopped at the 8-layer decoding limit.")
        return f"<template data-decoded-script>{html.escape(readable, quote=True)}</template>"

    safe_html = script_pattern.sub(make_script_inert, current)
    if len(steps) >= MAX_LAYERS and (_decode_emoji_layer(safe_html) is not None or _decode_byte_array_layer(safe_html) is not None):
        partial = True
        warnings.append("Stopped at the 8-layer decoding limit.")
    return DecodeResult(
        original=source,
        decoded_html=safe_html,
        scripts=scripts,
        steps=steps,
        warnings=list(dict.fromkeys(warnings)),
        partial=partial,
    )


async def start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if update.message:
        await update.message.reply_text(
            "HTML ডিকোডার বটে স্বাগতম। .html/.htm ফাইল অথবা HTML-সমৃদ্ধ .zip পাঠান। একাধিক আলাদা ফাইল একটির পর একটি পাঠাতে পারেন।\n\n"
            "আমি পরিচিত obfuscation layer শুধু static ভাবে বিশ্লেষণ করি; কোনো JavaScript চালাই না। "
            "ফলাফল inert script block-সহ .html.txt হিসেবে ফেরত যাবে।"
        )


async def help_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if update.message:
        await update.message.reply_text(
            "একটি .html/.htm ফাইল বা HTML ফাইল থাকা .zip Document হিসেবে পাঠান (সর্বোচ্চ 10 MB)। "
            "ZIP-এ সর্বোচ্চ 20টি HTML ফাইল প্রসেস হবে। একাধিক আলাদা ফাইলও একটির পর একটি পাঠাতে পারেন। "
            "সমর্থিত custom-symbol Base64/XOR এবং নির্দিষ্ট byte-array recurrence decode হবে। "
            "অন্য pattern অনুমান বা brute-force করা হয় না।"
        )


async def _send_decoded_result(message, filename: str, source: str) -> None:
    result = decode_html_source(source)
    leaf = filename.replace("\\", "/").split("/")[-1]
    stem = re.sub(r"\.(html?|xhtml|txt)$", "", leaf, flags=re.I) or "decoded"
    document_out = InputFile(
        io.BytesIO(result.decoded_html.encode("utf-8")),
        filename=f"{stem}.decoded.html.txt",
    )
    caption_parts = [
        "ডিকোড সম্পন্ন।",
        f"ধাপ: {len(result.steps)}" if result.steps else "সমর্থিত wrapper পাওয়া যায়নি।",
        "JavaScript চালানো হয়নি; script block-গুলো inert template হিসেবে রাখা হয়েছে।",
    ]
    caption_parts.extend(result.warnings[:3])
    await message.reply_document(document=document_out, caption="\n".join(caption_parts))

    if result.scripts:
        scripts_text = "\n\n/* ---- next extracted script ---- */\n\n".join(result.scripts)
        scripts_out = InputFile(
            io.BytesIO(scripts_text.encode("utf-8")),
            filename=f"{stem}.scripts.js.txt",
        )
        await message.reply_document(
            document=scripts_out,
            caption="শনাক্ত করা inline script-এর আলাদা text-only কপি। চালানো হয়নি।",
        )


def _safe_stem(filename: str) -> str:
    leaf = filename.replace("\\", "/").split("/")[-1]
    stem = re.sub(r"\.(html?|xhtml|txt)$", "", leaf, flags=re.I)
    return re.sub(r"[^A-Za-z0-9._-]+", "_", stem).strip("._")[:80] or "decoded"


async def _send_zip_results(message, archive_bytes: bytes, archive_name: str) -> None:
    result_buffer = io.BytesIO()
    processed = skipped = total_size = 0
    stems_seen: dict[str, int] = {}
    try:
        with zipfile.ZipFile(io.BytesIO(archive_bytes), "r") as source_zip:
            candidates = [
                item for item in source_zip.infolist()
                if not item.is_dir()
                and item.filename.lower().endswith((".html", ".htm", ".xhtml", ".txt"))
            ]
            if len(candidates) > MAX_ZIP_FILES:
                await message.reply_text(f"ZIP-এ সর্বোচ্চ {MAX_ZIP_FILES}টি HTML/TXT ফাইল নেওয়া হয়।")
                return

            with zipfile.ZipFile(result_buffer, "w", compression=zipfile.ZIP_DEFLATED) as result_zip:
                for item in candidates:
                    mode = item.external_attr >> 16
                    if stat.S_ISLNK(mode) or item.flag_bits & 0x1:
                        skipped += 1
                        continue
                    if item.file_size > MAX_ZIP_MEMBER_BYTES:
                        skipped += 1
                        continue
                    total_size += item.file_size
                    if total_size > MAX_ZIP_TOTAL_BYTES:
                        await message.reply_text("ZIP-এর মোট uncompressed আকার 20 MB ছাড়ালে বাকি ফাইল বাদ দেওয়া হয়।")
                        break
                    if item.compress_size and item.file_size / item.compress_size > MAX_ZIP_RATIO:
                        skipped += 1
                        continue
                    try:
                        source = source_zip.read(item).decode("utf-8", errors="replace")
                    except (OSError, RuntimeError, zipfile.BadZipFile):
                        skipped += 1
                        continue

                    decoded = decode_html_source(source)
                    stem = _safe_stem(item.filename)
                    stems_seen[stem] = stems_seen.get(stem, 0) + 1
                    unique = f"{processed + 1:02d}_{stem}"
                    if stems_seen[stem] > 1:
                        unique += f"_{stems_seen[stem]}"
                    result_zip.writestr(f"{unique}.decoded.html.txt", decoded.decoded_html)
                    if decoded.scripts:
                        scripts = "\n\n/* ---- next extracted script ---- */\n\n".join(decoded.scripts)
                        result_zip.writestr(f"{unique}.scripts.js.txt", scripts)
                    processed += 1
    except (zipfile.BadZipFile, OSError):
        await message.reply_text("ZIP-টি খোলা যায়নি। valid .zip archive পাঠান।")
        return

    if not processed:
        await message.reply_text("ZIP-এ প্রসেস করার মতো HTML/HTM/XHTML/TXT ফাইল পাওয়া যায়নি।")
        return
    result_buffer.seek(0)
    caption = f"ZIP decode শেষ: {processed}টি HTML ফাইল প্রসেস হয়েছে।"
    if skipped:
        caption += f" {skipped}টি বড়, encrypted বা symlink entry বাদ গেছে।"
    archive_stem = re.sub(r"\.zip$", "", _safe_stem(archive_name), flags=re.I) or "decoded"
    await message.reply_document(
        document=InputFile(
            result_buffer,
            filename=f"{archive_stem}.decoded.zip",
        ),
        caption=caption,
    )


async def handle_document(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    message = update.effective_message
    if not message or not message.document:
        return
    document = message.document
    filename = document.file_name or "uploaded.html"
    is_zip = filename.lower().endswith(".zip")
    is_html = filename.lower().endswith((".html", ".htm", ".xhtml", ".txt"))
    if not is_zip and not is_html:
        await message.reply_text("দয়া করে .html/.htm/.xhtml/.txt অথবা HTML-সমৃদ্ধ .zip পাঠান।")
        return
    if document.file_size and document.file_size > MAX_FILE_BYTES:
        await message.reply_text("ফাইল 10 MB-এর বেশি। ছোট ফাইল পাঠান।")
        return

    await message.chat.send_action(ChatAction.TYPING)
    try:
        telegram_file = await document.get_file()
        buffer = io.BytesIO()
        await telegram_file.download_to_memory(out=buffer)
        if buffer.tell() > MAX_FILE_BYTES:
            await message.reply_text("ফাইল 10 MB-এর বেশি।")
            return
        payload = buffer.getvalue()
    except Exception:
        logger.exception("Could not download the user's document from Telegram")
        await message.reply_text("Telegram থেকে ফাইলটি পড়া যায়নি। আবার পাঠিয়ে দেখুন।")
        return

    if is_zip:
        await _send_zip_results(message, payload, filename)
    else:
        await _send_decoded_result(message, filename, payload.decode("utf-8", errors="replace"))


async def handle_non_document(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if update.message:
        await update.message.reply_text("HTML/HTM ফাইল বা HTML-সমৃদ্ধ ZIP-টি Document হিসেবে পাঠান। একাধিক হলে একটির পর একটি পাঠান।")


def main() -> None:
    token = BOT_TOKEN.strip()
    if not token or token == "PASTE_YOUR_BOTFATHER_TOKEN_HERE":
        raise SystemExit(
            "Open this file and replace PASTE_YOUR_BOTFATHER_TOKEN_HERE with your BotFather token."
        )

    app = Application.builder().token(token).build()
    app.add_handler(CommandHandler("start", start))
    app.add_handler(CommandHandler("help", help_command))
    app.add_handler(MessageHandler(filters.Document.ALL, handle_document))
    app.add_handler(MessageHandler(~filters.COMMAND & ~filters.Document.ALL, handle_non_document))

    print("Bot is running. Press Ctrl+C to stop. The token is held in memory only.")
    app.run_polling(allowed_updates=Update.ALL_TYPES)


if __name__ == "__main__":
    main()
