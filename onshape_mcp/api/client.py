"""Onshape API client for REST API communication."""

import base64
import httpx
from typing import Any, Dict, Optional
from pydantic import BaseModel
from loguru import logger


def _raise_for_status(response: httpx.Response, method: str, url: str) -> None:
    """Raise HTTPStatusError on 4xx/5xx, with Onshape's response body in the message.

    `Response.raise_for_status()` reports only the status line; Onshape's
    diagnosis (which parameter it choked on) is in the body.
    """
    if response.status_code >= 400:
        raise httpx.HTTPStatusError(
            f"HTTP {response.status_code} from {method} {url}: {response.text[:1000]}",
            request=response.request,
            response=response,
        )


class OnshapeCredentials(BaseModel):
    """Onshape API credentials."""

    access_key: str
    secret_key: str
    base_url: str = "https://cad.onshape.com"


class OnshapeClient:
    """Client for interacting with Onshape REST API.

    Use as an async context manager to ensure proper cleanup:
        async with OnshapeClient(credentials) as client:
            result = await client.get("/api/v9/documents")
    """

    def __init__(self, credentials: OnshapeCredentials):
        """Initialize the Onshape client.

        Args:
            credentials: Onshape API credentials (access key and secret key)
        """
        self.credentials = credentials
        self.base_url = credentials.base_url
        self._client: Optional[httpx.AsyncClient] = None
        self._own_client = False

    async def __aenter__(self):
        """Async context manager entry."""
        self._client = httpx.AsyncClient(timeout=30.0)
        self._own_client = True
        return self

    async def __aexit__(self, exc_type, exc_val, exc_tb):
        """Async context manager exit - ensures cleanup."""
        await self.close()
        return False

    def _ensure_client(self):
        """Ensure HTTP client is initialized."""
        if self._client is None:
            # Create client if not using context manager (backwards compatibility)
            self._client = httpx.AsyncClient(timeout=30.0)
            self._own_client = True

    def _get_auth_header(self) -> str:
        """Generate Basic Auth header from credentials.

        Returns:
            Authorization header value
        """
        auth_string = f"{self.credentials.access_key}:{self.credentials.secret_key}"
        encoded = base64.b64encode(auth_string.encode()).decode()
        return f"Basic {encoded}"

    def _sanitize_for_logging(self, data: Any, max_length: int = 200) -> str:
        """Sanitize sensitive data for logging.

        Args:
            data: Data to sanitize
            max_length: Maximum length of output string

        Returns:
            Sanitized string safe for logging
        """
        if isinstance(data, dict):
            sanitized = {}
            for k, v in data.items():
                if k.lower() in {
                    "authorization",
                    "api_key",
                    "secret",
                    "password",
                    "token",
                    "access_key",
                    "secret_key",
                }:
                    sanitized[k] = "***REDACTED***"
                else:
                    sanitized[k] = v
            return str(sanitized)[:max_length]

        result = str(data)
        if len(result) > max_length:
            return result[:max_length] + "... (truncated)"
        return result

    async def get(self, path: str, params: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        """Make a GET request to Onshape API.

        Args:
            path: API endpoint path (e.g., "/api/v9/documents")
            params: Query parameters

        Returns:
            JSON response data
        """
        url = f"{self.base_url}{path}"
        headers = {
            "Authorization": self._get_auth_header(),
            "Accept": "application/json;charset=UTF-8; qs=0.09",
        }

        self._ensure_client()
        logger.debug(f"GET {url} with params: {self._sanitize_for_logging(params)}")
        response = await self._client.get(url, params=params, headers=headers)
        _raise_for_status(response, "GET", url)
        result = response.json()
        logger.debug(f"GET {url} response: {self._sanitize_for_logging(result, max_length=500)}")
        return result

    async def get_raw(
        self,
        path: str,
        params: Optional[Dict[str, Any]] = None,
        follow_redirects: bool = True,
    ) -> bytes:
        """Make a GET request that returns the raw response body.

        Used for binary payloads such as translation downloads and thumbnails
        where the response is not JSON.

        Args:
            path: API endpoint path
            params: Query parameters
            follow_redirects: Whether to follow 302s (Onshape often redirects
                external-data downloads to a signed URL)

        Returns:
            Raw response bytes
        """
        url = f"{self.base_url}{path}"
        headers = {
            "Authorization": self._get_auth_header(),
        }

        self._ensure_client()
        logger.debug(f"GET (raw) {url} with params: {self._sanitize_for_logging(params)}")
        response = await self._client.get(
            url, params=params, headers=headers, follow_redirects=follow_redirects
        )
        _raise_for_status(response, "GET", url)
        logger.debug(f"GET (raw) {url} returned {len(response.content)} bytes")
        return response.content

    async def get_raw_authed(
        self,
        path: str,
        params: Optional[Dict[str, Any]] = None,
        max_redirects: int = 5,
    ) -> bytes:
        """Raw GET that keeps the Authorization header across Onshape redirects.

        Endpoints such as the synchronous Part Studio STL export answer 307
        with a Location on a different Onshape host (a regional export
        server). httpx drops Authorization on a cross-origin redirect, so the
        export server rejects the follow-up with 401. This follows redirects
        by hand and re-sends the header only to `*.onshape.com` hosts.

        Args:
            path: API endpoint path
            params: Query parameters for the first request
            max_redirects: Redirect hops to follow before giving up

        Returns:
            Raw response bytes
        """
        from urllib.parse import urlparse

        url = f"{self.base_url}{path}"
        headers = {"Authorization": self._get_auth_header()}
        self._ensure_client()
        for _ in range(max_redirects + 1):
            logger.debug(f"GET (raw, authed) {url}")
            response = await self._client.get(
                url, params=params, headers=headers, follow_redirects=False
            )
            params = None
            location = response.headers.get("location")
            if response.status_code in (301, 302, 303, 307, 308) and location:
                url = str(response.url.join(location))
                parsed = urlparse(url)
                host = parsed.hostname or ""
                on_onshape = host == "onshape.com" or host.endswith(".onshape.com")
                if parsed.scheme != "https" or not on_onshape:
                    headers = {}
                continue
            _raise_for_status(response, "GET", url)
            return response.content
        raise RuntimeError(f"Too many redirects fetching {path}")

    async def post(
        self,
        path: str,
        data: Optional[Dict[str, Any]] = None,
        params: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        """Make a POST request to Onshape API.

        Args:
            path: API endpoint path
            data: JSON body data
            params: Query parameters

        Returns:
            JSON response data
        """
        url = f"{self.base_url}{path}"
        headers = {
            "Authorization": self._get_auth_header(),
            "Accept": "application/json;charset=UTF-8; qs=0.09",
            "Content-Type": "application/json;charset=UTF-8; qs=0.09",
        }

        self._ensure_client()
        logger.debug(f"POST {url} with params: {self._sanitize_for_logging(params)}")
        logger.debug(f"POST {url} data: {self._sanitize_for_logging(data, max_length=1000)}")
        response = await self._client.post(url, json=data, params=params, headers=headers)

        # Log error details if request failed
        if response.status_code >= 400:
            try:
                error_body = response.json()
                logger.error(
                    f"POST {url} failed with status {response.status_code}: {self._sanitize_for_logging(error_body)}"
                )
            except Exception:
                logger.error(
                    f"POST {url} failed with status {response.status_code}: {response.text[:500]}"
                )

        _raise_for_status(response, "POST", url)
        if not response.content:
            logger.debug(f"POST {url} returned empty body (status {response.status_code})")
            return {}
        result = response.json()
        logger.debug(f"POST {url} response: {self._sanitize_for_logging(result, max_length=500)}")
        return result

    async def delete(self, path: str, params: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        """Make a DELETE request to Onshape API.

        Args:
            path: API endpoint path
            params: Query parameters

        Returns:
            JSON response data
        """
        url = f"{self.base_url}{path}"
        headers = {
            "Authorization": self._get_auth_header(),
            "Accept": "application/json;charset=UTF-8; qs=0.09",
        }

        self._ensure_client()
        response = await self._client.delete(url, params=params, headers=headers)
        _raise_for_status(response, "DELETE", url)
        if not response.content:
            return {}
        return response.json()

    async def close(self):
        """Close the HTTP client and clean up resources."""
        if self._client and self._own_client:
            await self._client.aclose()
            self._client = None
