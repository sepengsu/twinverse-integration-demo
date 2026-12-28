"""UNIST의 AARB 서버에 G-code를 등록합니다. UNIST 안내에 적힌 요청 두 번을 보내고, 올라간 내용이 같은지 봅니다.

올리기만 합니다. 실행은 UNIST에서 사람이 스핀들을 켠 뒤에 합니다. 주소와 토큰은 site.env에만 적습니다.
"""

from __future__ import annotations

import asyncio
import hashlib
from typing import Any
from urllib.parse import quote

import httpx

from agent_shared.config import UnistSiteConfig


class UploadError(Exception):
    """화면에 그대로 보여 줄 실패 이유."""


def ready(site: UnistSiteConfig) -> bool:
    return bool(site.aarb_url and site.aarb_token.get_secret_value())


async def upload(site: UnistSiteConfig, name: str, text: str, process: str = "grinding") -> dict[str, Any]:
    data = text.encode("utf-8")
    sha = hashlib.sha256(data).hexdigest()
    headers = {"Authorization": f"Bearer {site.aarb_token.get_secret_value()}"}
    try:
        async with await asyncio.to_thread(httpx.AsyncClient, base_url=site.aarb_url, headers=headers, timeout=30) as client:
            sent = await client.post("/api/twin/blobs", content=data, headers={
                "Content-Type": "application/octet-stream", "X-File-Name": quote(name), "X-Sha256": sha})
            sent.raise_for_status()
            listed = await client.post("/api/twin/gcode", json={
                "file": {"sha256": sha, "size": len(data), "name": name}, "station": "gantry", "process": process})
            listed.raise_for_status()
            back = await client.get(f"/api/twin/blobs/{sha}")
            back.raise_for_status()
            if back.content != data:
                raise UploadError("서버에 올라간 내용이 보낸 것과 다릅니다. 다시 올리세요.")
            return {"program_id": listed.json()["programId"], "name": name, "size": len(data), "sha256": sha}
    except httpx.HTTPStatusError as exc:
        raise UploadError(f"AARB 서버가 받지 않았습니다({exc.response.status_code}). {exc.response.text[:200]}") from exc
    except (httpx.HTTPError, httpx.InvalidURL, ValueError, KeyError) as exc:
        raise UploadError(f"AARB 서버에 올리지 못했습니다({type(exc).__name__}). 인터넷과 site.env의 주소를 확인하세요.") from exc
