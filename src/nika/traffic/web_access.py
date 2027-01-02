from __future__ import annotations

import asyncio
import random
import shlex
from typing import TYPE_CHECKING

from nika.service.kathara import KatharaAPIALL
from nika.service.lab.checked_exec import checked_exec

if TYPE_CHECKING:
    from nika.net_env.base import NetworkEnvBase


class WebBrowsingTrafficGenerator:
    def __init__(
        self,
        net_env: NetworkEnvBase,
        request_delay_range: tuple[float, float] = (1.0, 5.0),
        pages_per_session_range: tuple[int, int] = (3, 10),
        loop_forever: bool = True,
    ):
        self.net_env = net_env
        lab_name = self.net_env.require_lab().name
        if not lab_name:
            raise ValueError("Kathara environment has no lab name.")
        urls = getattr(self.net_env, "web_urls", None)
        if not isinstance(urls, (list, tuple)) or not urls:
            raise ValueError("Web traffic requires a scenario with web_urls.")
        self.clients: list[str] = self.net_env.hosts
        self.web_domains: list[str] = []
        for url in urls:
            if not isinstance(url, str) or not url:
                raise ValueError("Each web URL must be a nonempty string.")
            if not url.startswith("http"):
                url = f"http://{url}"
            self.web_domains.append(url if url.endswith("/") else f"{url}/")

        self.kathara_api = KatharaAPIALL(lab_name=lab_name)
        self.request_delay_range = request_delay_range
        self.pages_per_session_range = pages_per_session_range
        self.loop_forever = loop_forever

    async def _browse_once(self, src_host: str, web_domain: str) -> str:
        cmd = f"ab -n 500 -c 200 -k {shlex.quote(web_domain)}"
        # A single campus batch transfers 125 MiB and can take over a minute.
        # Retrying a timeout could start another 500 requests on the same host.
        return await asyncio.to_thread(
            checked_exec, self.kathara_api.exec_cmd, src_host, cmd, timeout=300
        )

    async def _client_session(self, src_host: str) -> None:
        while True:
            num_pages = random.randint(*self.pages_per_session_range)

            pages = min(num_pages, len(self.web_domains))
            for web_domain in random.sample(self.web_domains, k=pages):
                await self._browse_once(src_host, web_domain)

                delay = random.uniform(*self.request_delay_range)
                await asyncio.sleep(delay)

            if not self.loop_forever:
                break

            session_pause = random.uniform(5.0, 15.0)
            await asyncio.sleep(session_pause)

    async def generate_traffic(self) -> None:
        """Run the configured browsing sessions until they finish or are cancelled."""
        tasks = [
            asyncio.create_task(self._client_session(client)) for client in self.clients
        ]
        await asyncio.gather(*tasks)
