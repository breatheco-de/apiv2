import logging
from decimal import Decimal
from typing import Any, Dict, Optional, Union

import requests

from breathecode.provisioning.utils.llm_client import LLMClientError, LLMConnectionError, register_llm_client

logger = logging.getLogger(__name__)


class LiteLLMError(LLMClientError):
    """Raised when the LiteLLM API returns an error or the request fails."""

    pass


@register_llm_client("litellm")
class LiteLLMClient:
    def __init__(
        self,
        base_url: Optional[str] = None,
        api_key: Optional[str] = None,
    ):
        """
        Initialize the client with explicit base_url/api_key.

        Credentials are expected to be resolved by our provisioning layer (see `get_llm_client`),
        so the client must not query the database internally.
        """
        if not base_url or not api_key:
            raise ValueError("LiteLLMClient requires base_url and api_key")

        self.base_url = base_url.rstrip("/")
        self.api_key = api_key
        self.headers = {
            "Authorization": f"Bearer {self.api_key}",
            "Content-Type": "application/json",
        }

    def test_connection(self, timeout: float = 15.0) -> None:
        """Ping LiteLLM using this client's configured base_url/api_key."""
        try:
            resp = requests.get(f"{self.base_url}/models", headers=self.headers, timeout=timeout)
        except requests.RequestException as exc:
            raise LLMConnectionError(f"LLM connection failed: {exc}") from exc

        if resp.status_code >= 400:
            message = self._extract_error_message(resp)
            raise LLMConnectionError(f"LLM connection failed with status {resp.status_code}: {message}")

    @staticmethod
    def _extract_error_message(resp: requests.Response) -> str:
        """
        Try to extract a useful error message from a LiteLLM (FastAPI-style) error response.
        """
        message = resp.text[:300]
        try:
            error_data = resp.json()
            detail = error_data.get("detail")
            if isinstance(detail, list) and detail:
                first = detail[0]
                if isinstance(first, dict):
                    msg = first.get("msg")
                    if msg:
                        message = msg
            elif isinstance(detail, str):
                message = detail
        except ValueError:
            # Response is not JSON; keep the raw text snippet
            pass

        return message

    def create_api_key(
        self,
        external_user_id: str,
        name: Optional[str] = None,
        metadata: Optional[Dict[str, Any]] = None,
        team_id: Optional[str] = None,
        timeout: float = 10.0,
    ) -> Dict[str, Any]:
        """
        Create a new API key for the given external_user_id in LiteLLM.

        Returns a normalized dict, e.g.:
        {
            "id": "<token_id>",        # stable id in LiteLLM
            "key": "<plaintext_key>",  # only shown once; do NOT log/persist in clear text
            "name": "<alias>",         # optional label
            "created_at": "...",       # ISO8601 if LiteLLM returns it
        }
        """
        url = f"{self.base_url.rstrip('/')}/key/generate"

        payload: Dict[str, Any] = {
            "user_id": external_user_id,
            "duration": "30d",
            "key_alias": name,
        }
        if isinstance(metadata, dict) and metadata:
            payload["metadata"] = metadata
        if team_id:
            payload["team_id"] = team_id
        try:
            resp = requests.post(url, headers=self.headers, json=payload, timeout=timeout)
        except requests.RequestException as exc:
            raise LiteLLMError(f"Error calling LiteLLM to create API key: {exc}") from exc

        if resp.status_code >= 400:
            message = self._extract_error_message(resp)
            raise LiteLLMError(f"Failed to create LiteLLM API key ({resp.status_code}): {message}")

        data: Dict[str, Any] = resp.json()

        return {
            "id": data.get("token_id"),
            "key": data.get("key"),
            "name": data.get("key_alias"),
            "created_at": data.get("created_at"),
        }

    def delete_api_keys(
        self,
        user_id: str,
        token_ids: list[str] = None,
        timeout: float = 10.0,
    ) -> bool:
        """
        Delete one or more API keys for the given user.

        Returns True if the operation succeeded (2xx status).
        """
        url = f"{self.base_url.rstrip('/')}/key/delete"
        payload: Dict[str, Any] = {
            "keys": token_ids,
        }

        try:
            resp = requests.post(url, headers=self.headers, json=payload, timeout=timeout)
        except requests.RequestException as exc:
            raise LiteLLMError(f"Error calling LiteLLM to delete API keys: {exc}") from exc

        if resp.status_code >= 400:
            message = self._extract_error_message(resp)
            raise LiteLLMError(f"Failed to delete LiteLLM API keys ({resp.status_code}): {message}")

        return True

    def get_user_info(
        self,
        user_id: str,
        timeout: float = 10.0,
    ) -> Dict[str, Any]:
        """
        Get LiteLLM user information (including usage) for the given user_id.

        Sends the user_id in the querystring, as expected by LiteLLM.
        Returns the raw JSON from LiteLLM (includes ``user_info.teams``: list of team_id strings).

        Keys are echoed at the root (e.g. ``user_id``, ``keys``, ``teams`` enrichments).
        Provisioning compares ``vendor_settings.team_id`` against ``user_info["teams"]``.
        """
        url = f"{self.base_url.rstrip('/')}/user/info"

        try:
            resp = requests.get(
                url,
                headers=self.headers,
                params={"user_id": user_id},
                timeout=timeout,
            )
        except requests.RequestException as exc:
            raise LiteLLMError(f"Error calling LiteLLM to get user info: {exc}") from exc

        if resp.status_code >= 400:
            message = self._extract_error_message(resp)
            raise LiteLLMError(f"Failed to get LiteLLM user info ({resp.status_code}): {message}")

        return resp.json()

    def create_user(
        self,
        user_id: str,
        user_alias: Optional[str] = None,
        metadata: Optional[Dict[str, Any]] = None,
        timeout: float = 10.0,
    ) -> Dict[str, Any]:
        """
        Create an internal user in LiteLLM.

        This is used when the user is not found in LiteLLM but we need to generate API keys.
        """
        url = f"{self.base_url.rstrip('/')}/user/new"

        if metadata is None:
            metadata = {}

        payload: Dict[str, Any] = {"user_id": user_id, "auto_create_key": False}
        if metadata:
            payload["metadata"] = metadata
        if user_alias:
            payload["user_alias"] = user_alias

        try:
            resp = requests.post(url, headers=self.headers, json=payload, timeout=timeout)
        except requests.RequestException as exc:
            raise LiteLLMError(f"Error calling LiteLLM to create user: {exc}") from exc

        if resp.status_code >= 400:
            message = self._extract_error_message(resp)
            raise LiteLLMError(f"Failed to create LiteLLM user ({resp.status_code}): {message}")

        try:
            return resp.json()
        except ValueError:
            return {"user_id": user_id}

    def delete_user(
        self,
        user_ids: list[str],
        timeout: float = 10.0,
    ) -> bool:
        """
        Delete one or more LiteLLM users and all of their API keys.

        Returns True if the operation succeeded (2xx status).
        """
        url = f"{self.base_url.rstrip('/')}/user/delete"

        payload: Dict[str, Any] = {
            "user_ids": user_ids,
        }

        try:
            resp = requests.post(url, headers=self.headers, json=payload, timeout=timeout)
        except requests.RequestException as exc:
            raise LiteLLMError(f"Error calling LiteLLM to delete user: {exc}") from exc

        if resp.status_code >= 400:
            message = self._extract_error_message(resp)
            raise LiteLLMError(f"Failed to delete LiteLLM user(s) ({resp.status_code}): {message}")

        return True

    def get_team_info(
        self,
        team_id: str,
        timeout: float = 10.0,
    ) -> Dict[str, Any]:
        """
        Fetch LiteLLM team metadata, including per-member spend and max_budget_in_team.

        Endpoint: GET /team/info?team_id=
        """
        url = f"{self.base_url.rstrip('/')}/team/info"

        try:
            resp = requests.get(
                url,
                headers=self.headers,
                params={"team_id": team_id},
                timeout=timeout,
            )
        except requests.RequestException as exc:
            raise LiteLLMError(f"Error calling LiteLLM to get team info: {exc}") from exc

        if resp.status_code >= 400:
            message = self._extract_error_message(resp)
            raise LiteLLMError(f"Failed to get LiteLLM team info ({resp.status_code}): {message}")

        return resp.json()

    def get_model_info(self, timeout: float = 10.0) -> Dict[str, Any]:
        """
        Fetch the LiteLLM model catalog (includes ``model_info.mode``).

        Endpoint: GET /model/info
        Returns the raw JSON, typically ``{"data": [{"model_name": "...", "model_info": {...}, ...}]}``.
        """
        url = f"{self.base_url.rstrip('/')}/model/info"

        try:
            resp = requests.get(url, headers=self.headers, timeout=timeout)
        except requests.RequestException as exc:
            raise LiteLLMError(f"Error calling LiteLLM to get model info: {exc}") from exc

        if resp.status_code >= 400:
            message = self._extract_error_message(resp)
            raise LiteLLMError(f"Failed to get LiteLLM model info ({resp.status_code}): {message}")

        return resp.json()

    def update_team_member(
        self,
        team_id: str,
        user_id: str,
        max_budget_in_team: Union[float, Decimal],
        *,
        budget_duration: None = None,
        tpm_limit: int | None = None,
        rpm_limit: int | None = None,
        timeout: float = 10.0,
    ) -> Dict[str, Any]:
        """
        Update a team member's Team Member Budget in LiteLLM.

        Endpoint: POST /team/member_update
        """
        url = f"{self.base_url.rstrip('/')}/team/member_update"
        payload: Dict[str, Any] = {
            "team_id": team_id,
            "user_id": user_id,
            "max_budget_in_team": float(max_budget_in_team),
            "budget_duration": budget_duration,
            "tpm_limit": tpm_limit,
            "rpm_limit": rpm_limit,
        }

        try:
            resp = requests.post(url, headers=self.headers, json=payload, timeout=timeout)
        except requests.RequestException as exc:
            raise LiteLLMError(f"Error calling LiteLLM to update team member: {exc}") from exc

        if resp.status_code >= 400:
            message = self._extract_error_message(resp)
            raise LiteLLMError(f"Failed to update LiteLLM team member ({resp.status_code}): {message}")

        try:
            return resp.json()
        except ValueError:
            return {
                "team_id": team_id,
                "user_id": user_id,
                "max_budget_in_team": float(max_budget_in_team),
            }

    def list_teams(self, timeout: float = 10.0) -> Dict[str, Any]:
        url = f"{self.base_url.rstrip('/')}/v2/team/list"

        try:
            resp = requests.get(url, headers=self.headers, timeout=timeout)
        except requests.RequestException as exc:
            raise LiteLLMError(f"Failed calling LiteLLM to get teams: {exc}") from exc

        if resp.status_code >= 400:
            message = self._extract_error_message(resp)
            raise LiteLLMError(f"Failed to get LiteLLM teams ({resp.status_code}): {message}")

        return resp.json()

    def get_budgets_info(self, budgets: list[str], timeout: float = 10.0) -> list[Dict[str, Any]]:
        """
        Get budget details for the provided LiteLLM budget ids.

        Endpoint: POST /budget/info with payload {"budgets": [...]}.
        """
        url = f"{self.base_url.rstrip('/')}/budget/info"
        payload: Dict[str, Any] = {"budgets": budgets}

        try:
            resp = requests.post(url, headers=self.headers, json=payload, timeout=timeout)
        except requests.RequestException as exc:
            raise LiteLLMError(f"Failed calling LiteLLM to get budgets info: {exc}") from exc

        if resp.status_code >= 400:
            message = self._extract_error_message(resp)
            raise LiteLLMError(f"Failed to get LiteLLM budgets info ({resp.status_code}): {message}")

        return resp.json()

    def add_user_to_team(
        self,
        team_id: str,
        user_ids: list[str],
        max_budget_in_team: float | None = None,
        timeout: float = 10.0,
    ) -> bool:
        url = f"{self.base_url.rstrip('/')}/team/member_add"
        members = [{"user_id": user_id, "role": "user"} for user_id in user_ids if user_id]
        payload: Dict[str, Any] = {
            "team_id": team_id,
            "member": members,
        }
        if max_budget_in_team is not None:
            payload["max_budget_in_team"] = float(max_budget_in_team)

        try:
            resp = requests.post(url, headers=self.headers, json=payload, timeout=timeout)
        except requests.RequestException as exc:
            raise LiteLLMError(f"Failed calling LiteLLM to add team members: {exc}") from exc

        if resp.status_code >= 400:
            message = self._extract_error_message(resp)
            raise LiteLLMError(f"Failed to add LiteLLM team members ({resp.status_code}): {message}")

        return True
