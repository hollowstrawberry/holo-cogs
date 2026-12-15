import asyncio
from copy import copy
from typing import ClassVar
from redbot.core import commands

from agent.tools.base import ToolBase
from agent.types import Function, Parameters, ToolCall, CompletionResult, ImageQuality
from agent.utils import add_xml_group, command_allowed, get_bot_avatar_emote, RecordingContext, debug
from agent.views.command_confirm import ConfirmView
from agent.context_builder import ContextBuilder


class RunCommandTool(ToolBase):
    display_name: ClassVar = "command_run"
    settings: ClassVar = {
        "command_confirmation_timeout": "30",
    }
    schema: ClassVar = ToolCall(
        Function(
            name="run_command",
            description=(
                "Run a discord bot command on the user's behalf, after they confirm. "
                "The only way to use commands is by calling this tool, sending commands in chat won't work. "
                "Commands and usage can be found with the search_commands tool."
            ),
            parameters=Parameters(
                properties={
                    "command": {
                        "type": "string",
                        "description": "The exact command name, including subcommands.",
                    },
                    "arguments": {
                        "type": "string",
                        "description": "Command arguments as the user would type them.",
                    },
                },
                required=["command"],
            ),
        )
    )

    async def run(self, arguments: dict[str, object]) -> str | dict:
        bot = self.cog.bot
        name = " ".join(str(arguments.get("command", "")).split())
        args = str(arguments.get("arguments", "")).strip()
        prefixes = await bot.get_valid_prefixes(self.ctx.guild)
        prefixes = sorted(prefixes, key=len, reverse=True)
        name = next((name.removeprefix(p).strip() for p in prefixes if name.startswith(p)), name)
        prefix = next((p for p in reversed(prefixes) if not p.startswith("<@")), prefixes[-1])
        command_str = f"{prefix}{name} {args}".rstrip()

        command = bot.get_command(name)
        if not command:
            return "<error>This command was not found.</error>"

        message = copy(self.ctx.message)
        message.content = command_str
        ctx: RecordingContext = await bot.get_context(message, cls=RecordingContext)

        if not await command_allowed(copy(ctx), command, visible_only=True):
            return "<error>The user is not allowed to run this command.</error>"
        if len(message.content) > 1800:
            return "<error>The command is too long.</error>"

        timeout = self.get_setting_int("command_confirmation_timeout", 5, 120) or 30
        avatar_emote = await get_bot_avatar_emote(self.cog.bot)
        question = f"{avatar_emote} {ctx.me.display_name} wants to run this command for you:"
        answer = await ConfirmView.ask(self.ctx, question, command_str, timeout)

        if answer is None:
            return "<result>The user did not respond in time, so the command did not run.</result>"
        elif answer is False:
            return "<result>The user declined to run the command.</result>"

        errors: list[commands.CommandError] = []

        async def record_error(other_ctx: commands.Context, error: commands.CommandError):
            if other_ctx is ctx:
                errors.append(error)

        bot.add_listener(record_error, "on_command_error")
        try:
            await bot.invoke(ctx)
            await asyncio.sleep(0)
        finally:
            bot.remove_listener(record_error, "on_command_error")

        result = {}
        result_messages = await ContextBuilder(self.cog).build_context(
            ctx, ctx.sent_messages, self.cog.config[ctx.guild], CompletionResult(), self.cog.encoding
        )
        add_xml_group(result, result_messages.messages(ImageQuality.NONE), "command_response")
        add_xml_group(result, [debug(e) for e in errors], "command_error")
        if any(not isinstance(error, (commands.CommandInvokeError, commands.ConversionError)) for error in errors):
            result["usage"] = f"{prefix}{command.qualified_name} {command.signature}"  # user error

        silent = "The command ran successfully without a message response."
        return {"result": result or silent}
