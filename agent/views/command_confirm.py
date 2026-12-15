import asyncio
import discord
from typing import cast
from datetime import datetime, timedelta
from redbot.core import commands

from agent.utils import discard_message


class ConfirmButtons(discord.ui.ActionRow["ConfirmView"]):
    @discord.ui.button(label="Yes", style=discord.ButtonStyle.success)
    async def yes(self, interaction: discord.Interaction, button: discord.ui.Button):
        assert self.view
        await self.view.answer(interaction, True)

    @discord.ui.button(label="No", style=discord.ButtonStyle.danger)
    async def no(self, interaction: discord.Interaction, button: discord.ui.Button):
        assert self.view
        await self.view.answer(interaction, False)


class ConfirmView(discord.ui.LayoutView):
    """Ask the invoking user to approve a command."""

    def __init__(self, author: discord.abc.User, question: str, command: str, color: discord.Color, timeout: int):
        super().__init__(timeout=timeout)
        self.author = author
        self.confirmed: bool | None = None
        command = command.replace("`", "`\u200b")
        timer = f"-# (Cancels in <t:{int((datetime.now() + timedelta(seconds=timeout + 1)).timestamp())}:R>)"
        self.add_item(
            discord.ui.Container(
                discord.ui.TextDisplay(f"{question}\n```css\n{command}```\n{timer}"),
                ConfirmButtons(),
                accent_color=color,
            )
        )

    @classmethod
    async def ask(cls, ctx: commands.Context, question: str, command: str, timeout: int) -> bool | None:
        view = cls(cast(discord.User, ctx.author), question, command, await ctx.embed_color(), timeout)
        message = await ctx.send(view=view, allowed_mentions=discord.AllowedMentions.none())
        try:
            await view.wait()
        finally:
            asyncio.create_task(discard_message(message))
        return view.confirmed

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id == self.author.id:
            return True
        await interaction.response.send_message("This confirmation isn't for you.", ephemeral=True)
        return False

    async def answer(self, interaction: discord.Interaction, confirmed: bool) -> None:
        self.confirmed = confirmed
        self.stop()
        await interaction.response.defer()
