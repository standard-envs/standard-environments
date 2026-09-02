"""frp server-plugin wire types (frp 0.71.0 ``doc/server_plugin.md``); only
the fields the GE plugin decides on are modelled."""

from __future__ import annotations

from enum import StrEnum
from typing import Any

from pydantic import BaseModel, ConfigDict, Field

__all__ = ["PluginOp", "PluginRequest", "PluginResponse", "accept", "reject"]


class PluginOp(StrEnum):
    LOGIN = "Login"
    NEW_PROXY = "NewProxy"
    CLOSE_PROXY = "CloseProxy"
    PING = "Ping"
    NEW_WORK_CONN = "NewWorkConn"
    NEW_USER_CONN = "NewUserConn"


class PluginRequest(BaseModel):
    model_config = ConfigDict(extra="ignore")

    version: str = Field(default="0.1.0")
    op: PluginOp
    content: dict[str, Any] = Field(default_factory=dict)

    @property
    def _user_info(self) -> dict[str, Any]:
        # Login carries `user`/`metas` flat; NewProxy, CloseProxy, and Ping
        # nest them under `user` (frps `UserInfo`). Observed live, 2026-09-02.
        user = self.content.get("user")
        return user if isinstance(user, dict) else self.content

    @property
    def user(self) -> str:
        return str(self._user_info.get("user") or "")

    @property
    def token(self) -> str:
        metas = self._user_info.get("metas")
        if not isinstance(metas, dict):
            return ""
        return str(metas.get("token") or "")

    @property
    def run_id(self) -> str:
        """frps' id for one connector session; a replacement gets a new one."""
        return str(self._user_info.get("run_id") or "")

    @property
    def proxy_name(self) -> str:
        return str(self.content.get("proxy_name") or "")

    @property
    def proxy_type(self) -> str:
        return str(self.content.get("proxy_type") or "")

    @property
    def remote_port(self) -> int | None:
        value = self.content.get("remote_port")
        return value if isinstance(value, int) else None


class PluginResponse(BaseModel):
    reject: bool = False
    reject_reason: str = ""
    unchange: bool = True
    content: dict[str, Any] | None = None


def accept() -> PluginResponse:
    return PluginResponse()


def reject(reason: str) -> PluginResponse:
    return PluginResponse(reject=True, reject_reason=reason)
