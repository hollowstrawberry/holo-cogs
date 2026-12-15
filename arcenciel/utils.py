import re
import logging
import asyncio
import discord
import contextlib
from io import BytesIO
from PIL import Image, ImageDraw
from typing import Coroutine
from rapidfuzz import fuzz
from redbot.core import commands

from arcenciel.types import SplitType
from arcenciel.constants import (
    MAX_MESSAGE_LENGTH,
    LORA_PATTERN,
    NEWLINE_SEPARATOR_PATTERN,
    PIPE_SEPARATOR_PATTERN,
    UUID_PREFIX_PATTERN,
    NUMERIC_PREFIX_PATTERN,
    LORA_PREFIX_PATTERN,
)

log = logging.getLogger("red.bz_cogs.arcenciel")


def debug(obj: object):
    name = getattr(obj, "__qualname__", type(obj).__qualname__)
    return f"{name}: {obj}"


async def send_response(context: commands.Context | discord.Interaction, **kwargs) -> discord.Message | None:
    if isinstance(context, discord.Interaction):
        assert isinstance(context.channel, discord.abc.Messageable)
        if context.response.is_done():
            kwargs["view"] = kwargs.get("view", None)
            kwargs["embed"] = kwargs.get("embed", None)
            kwargs["attachments"] = [kwargs.pop("file")] if "file" in kwargs else []
            kwargs.pop("ephemeral", None)
            msg = await context.edit_original_response(**kwargs)
        else:
            msg = await context.followup.send(**kwargs)
        try:
            return await context.channel.fetch_message(msg.id)  # the other objects expire
        except discord.NotFound:
            log.exception("Grabbing interaction message")
            return None
    else:
        return await context.send(**kwargs)


async def gather_raise_all(*coroutines: Coroutine | None) -> None:
    real_coroutines = [coro for coro in coroutines if coro is not None]
    results = await asyncio.gather(*real_coroutines, return_exceptions=True)
    if errors := [res for res in results if isinstance(res, BaseException)]:
        raise BaseExceptionGroup("gather_raise_all", errors)


def is_nsfw(channel: discord.abc.Messageable) -> bool:
    if isinstance(channel, discord.TextChannel):
        return channel.nsfw
    elif isinstance(channel, discord.Thread) and channel.parent:
        return channel.parent.nsfw
    else:
        return False


def make_batches(sequence: list, n: int) -> list[list]:
    return [sequence[i : i + n] for i in range(0, len(sequence), n)]


def scale_to_size(width: int, height: int, pixels: int) -> tuple[int, int]:
    scale = (pixels / (width * height)) ** 0.5
    return int(width * scale), int(height * scale)


def normalize_image(b: bytes | BytesIO, max_pixels: int) -> bytes:
    b = b if isinstance(b, BytesIO) else BytesIO(b)
    b.seek(0)
    image = Image.open(b)
    if image.width * image.height > max_pixels:
        width, height = scale_to_size(image.width, image.height, max_pixels)
        image = image.resize((width, height), Image.Resampling.LANCZOS)
    fp = BytesIO()
    image.save(fp, "PNG")
    return fp.getvalue()


def filter_names(options: dict, current: str, strict: bool = False) -> dict:
    results = {}
    ratios = [(item, fuzz.partial_ratio(current.lower(), item.lower())) for item in options]
    sorted_options = sorted(ratios, key=lambda x: x[1], reverse=True)
    for item, ratio in sorted_options:
        if strict and ratio < 75:
            continue
        results[item] = options[item]
    return results


def clean_tag(tag: str) -> str:
    tag = tag.lower().strip()
    if len(tag) > 3:
        return tag.replace("_", " ").replace("(", "\\(").replace(")", "\\)")
    else:
        return tag


def clean_model(name: str) -> str:
    name = UUID_PREFIX_PATTERN.sub("", name)
    name = NUMERIC_PREFIX_PATTERN.sub("", name)
    name = LORA_PREFIX_PATTERN.sub("", name)
    return name


def parse_prompts(payload: dict) -> None:
    payload["prompt"] = payload.get("prompt", "").strip()
    if "attentionCouple" in payload and "||" in payload["prompt"]:
        payload["prompt"] = NEWLINE_SEPARATOR_PATTERN.sub(", ", payload["prompt"])
        payload["prompt"] = PIPE_SEPARATOR_PATTERN.sub("\n", payload["prompt"])
    for lora, name, weight in LORA_PATTERN.findall(payload["prompt"]):
        name = name.replace(".safetensors", "") + ".safetensors"
        payload.setdefault("loras", [])
        payload["prompt"] = payload["prompt"].replace(lora, "").replace(", ,", ",").strip()
        if name not in [other["name"] for other in payload["loras"]]:
            payload["loras"].append({"name": name, "weight": weight})
    for region in payload.get("attentionCouple", {}).get("regions", []):
        region["prompt"] = LORA_PATTERN.sub("", region["prompt"]).replace(", ,", ",").strip()


def extend_negative_prompt(base_prompt: str, extra_prompt: str) -> str:
    """Adds unique comma-separated terms."""
    if base_prompt and extra_prompt:
        base_tags = [tag.strip() for tag in base_prompt.split(",")]
        extra_tags = [tag.strip() for tag in extra_prompt.split(",")]
        base_tags += [tag for tag in extra_tags if tag not in base_tags]
        return ", ".join([tag for tag in base_tags if tag])
    return base_prompt or extra_prompt


def clamp(value: int, min_value: int, max_value: int) -> int:
    return max(min_value, min(max_value, value))


def make_region_mask(width: int, height: int, rect: tuple[int, int, int, int]) -> bytes:
    # Same logic as Arc Web: black full image, target region transparent.
    img = Image.new("RGBA", (width, height), (0, 0, 0, 255))
    draw = ImageDraw.Draw(img)

    x, y, w, h = rect
    x2 = x + max(1, w) - 1
    y2 = y + max(1, h) - 1
    draw.rectangle((x, y, x2, y2), fill=(0, 0, 0, 0))

    buf = BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


def build_split_masks(width: int, height: int, split_percent: float, layout: str) -> list[tuple[str, bytes]]:
    if layout == SplitType.VERTICAL.value:
        split_y = clamp(round(height * (split_percent / 100.0)), 1, height - 1)
        rects = [(0, 0, width, split_y), (0, split_y, width, height - split_y)]  # region 1  # region 2
    else:
        split_x = clamp(round(width * (split_percent / 100.0)), 1, width - 1)
        rects = [(0, 0, split_x, height), (split_x, 0, width - split_x, height)]  # region 1  # region 2

    out: list[tuple[str, bytes]] = []
    for i, rect in enumerate(rects, start=1):
        filename = f"attention-region-{i}-{width}x{height}.png"
        out.append((filename, make_region_mask(width, height, rect)))
    return out


def edit_regional_prompts(shared_prompt: str, *prompts: str) -> list[str]:
    shared_prompt = shared_prompt.strip(" ,") + ", "
    edited_prompts = list(prompts)
    for i, prompt in enumerate(prompts):
        prompt = shared_prompt + prompt.replace("||", "").replace("[R1]", "").replace("[R2]", "").strip()
        prompt = LORA_PATTERN.sub("", prompt).strip()
        edited_prompts[i] = prompt
    final_prompt = " || ".join(edited_prompts)
    return [final_prompt, *edited_prompts]


async def discard_message(message: discord.Message | None):
    """Delete a message while ignoring exceptions."""
    if not message:
        return
    with contextlib.suppress(discord.HTTPException):
        await message.delete()


async def discard_view(message: discord.Message | None, view: discord.ui.View | discord.ui.LayoutView | None = None):
    """Removes or sets the view from a message while ignoring exceptions."""
    if not message:
        return
    with contextlib.suppress(discord.HTTPException):
        await message.edit(view=view)


async def chunk_and_send(ctx: commands.Context, full_text: str, do_reply: bool):
    base_lines = full_text.splitlines(keepends=True)
    lines = []
    for base_line in base_lines:
        if len(base_line) > MAX_MESSAGE_LENGTH:
            while len(base_line) > MAX_MESSAGE_LENGTH:
                lines.append(base_line)
                base_line = base_line[:MAX_MESSAGE_LENGTH]
        else:
            lines.append(base_line)

    chunks = []
    current = ""
    in_code = False
    code_lang = ""

    def flush_chunk():
        nonlocal current, in_code, code_lang
        if in_code:
            current += "```\n"  # close open fence
        if current:
            chunks.append(current)
        # start new
        current = ""
        if in_code:
            # re-open fence with language
            current += f"```{code_lang}\n"

    for line in lines:
        if m := re.match(r"^```(\w*)\s*$", line):
            if m.group(1):
                in_code = True
                code_lang = m.group(1)
            else:
                in_code = not in_code
        if len(current) + len(line) > MAX_MESSAGE_LENGTH:
            flush_chunk()
        current += line

    flush_chunk()

    for chunk in chunks:
        if do_reply:
            await ctx.reply(chunk, allowed_mentions=discord.AllowedMentions.none(), mention_author=False)
            do_reply = False
        else:
            await ctx.send(chunk, allowed_mentions=discord.AllowedMentions.none())
