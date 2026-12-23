import logging
import aiohttp
from typing import ClassVar
from xml.etree import ElementTree

from agent.utils import farenheit_to_celsius, debug
from agent.types import ToolCall, Function, Parameters
from agent.tools.base import ToolBase
from agent.constants import FARENHEIT_PATTERN

log = logging.getLogger("agent.wolframalpha")


class WolframAlphaTool(ToolBase):
    display_name: ClassVar = "wolfram_alpha"
    apis: ClassVar = [("wolframalpha", "appid")]
    schema: ClassVar = ToolCall(
        Function(
            name="ask_wolframalpha",
            description=(
                "Asks Wolfram Alpha about math, exchange rates, or the weather. Do not use for price checks or other searches."
            ),
            parameters=Parameters(
                properties={
                    "query": {
                        "type": "string",
                        "description": "A math operation, currency conversion, or weather question.",
                    }
                },
                required=["query"],
            ),
        )
    )

    async def run(self, arguments: dict) -> dict | str:
        api_key = (await self.ctx.bot.get_shared_api_tokens("wolframalpha")).get("appid")
        if not api_key:
            log.error("No appid set for wolframalpha")
            return "<error>An error occured while asking Wolfram Alpha.</error>"

        url = "http://api.wolframalpha.com/v2/query?"
        query = arguments["query"]
        payload = {"input": query, "appid": api_key}

        try:
            async with self.cog.session.get(url, params=payload, headers=self.headers) as response:
                response.raise_for_status()
                result = await response.text()
        except (aiohttp.ClientError, TimeoutError) as error:
            log.warning(f"Asking Wolfram Alpha: {debug(error)}")
            return "<error>An error occured while asking Wolfram Alpha.</error>"

        root = ElementTree.fromstring(result)
        plaintext = []
        for pt in root.findall(".//plaintext"):
            if pt.text:
                plaintext.append(pt.text.capitalize())
        if not plaintext:
            return "<error>Wolfram Alpha is unable to answer the question. Find a different way to answer.</error>"
        content = "\n".join(plaintext[:3])  # lines after the 3rd are often irrelevant in answers such as currency conversion

        if FARENHEIT_PATTERN.search(content):
            content = FARENHEIT_PATTERN.sub(farenheit_to_celsius, content)

        return {
            "wolfram_alpha": {
                "question": query,
                "answer": content,
            }
        }
