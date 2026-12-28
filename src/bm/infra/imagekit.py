"""ImageKit integration isolated behind a provider interface.

All binary product images are stored in ImageKit (Free plan). Private credentials stay
exclusively on the backend; the browser never sees `BM_IMAGEKIT_PRIVATE_KEY`.
"""

from __future__ import annotations

import hashlib
import hmac
import re
import time
import uuid
from dataclasses import dataclass
from typing import Protocol

import httpx

from bm.config import Settings

ALLOWED_IMAGE_MIME_TYPES: tuple[str, ...] = ("image/jpeg", "image/png", "image/webp")
IMAGEKIT_UPLOAD_URL = "https://upload.imagekit.io/api/v1/files/upload"
IMAGEKIT_API_BASE = "https://api.imagekit.io/v1"
_SAFE_FILENAME_RE = re.compile(r"[^A-Za-z0-9._-]+")


class ImageProviderError(RuntimeError):
    """Raised when ImageKit rejects or fails an upload/delete request."""


class ImageProviderNotConfigured(ImageProviderError):
    """Raised when ImageKit credentials have not been configured in the environment."""


@dataclass(frozen=True, slots=True)
class UploadedImageAsset:
    provider: str
    file_id: str
    file_path: str
    url: str
    thumbnail_url: str | None
    image_format: str | None
    mime_type: str
    width: int | None
    height: int | None
    size_bytes: int


@dataclass(frozen=True, slots=True)
class UploadAuthPayload:
    public_key: str
    upload_url: str
    token: str
    expire: int
    signature: str
    folder: str


class ProductImageProvider(Protocol):
    provider_name: str

    @property
    def configured(self) -> bool: ...

    def build_upload_auth(self, *, folder: str) -> UploadAuthPayload: ...

    def upload_image(
        self,
        *,
        data: bytes,
        filename: str,
        mime_type: str,
        folder: str,
    ) -> UploadedImageAsset: ...

    def delete_image(self, *, file_id: str) -> None: ...


def detect_image_mime(data: bytes) -> str | None:
    """Sniff magic bytes so a renamed non-image cannot slip past a declared MIME type."""
    if len(data) >= 3 and data[:3] == b"\xff\xd8\xff":
        return "image/jpeg"
    if len(data) >= 8 and data[:8] == b"\x89PNG\r\n\x1a\n":
        return "image/png"
    if len(data) >= 12 and data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    return None


def safe_image_filename(original: str, *, mime_type: str) -> str:
    ext = {"image/jpeg": ".jpg", "image/png": ".png", "image/webp": ".webp"}.get(mime_type, ".jpg")
    stem = _SAFE_FILENAME_RE.sub("-", (original or "product").rsplit("/", 1)[-1]).strip("-.")
    if not stem:
        stem = "product"
    base = stem.rsplit(".", 1)[0][:60] or "product"
    return f"{base}-{uuid.uuid4().hex[:10]}{ext}"


def normalize_folder(base: str, business_id: uuid.UUID, product_id: uuid.UUID) -> str:
    root = "/" + "/".join(part for part in base.strip().split("/") if part)
    if root == "/":
        root = "/nas-products"
    return f"{root}/{business_id}/{product_id}"


class ImageKitProvider:
    """ImageKit REST & signed-upload adapter."""

    provider_name = "imagekit"

    def __init__(
        self,
        *,
        public_key: str | None,
        private_key: str | None,
        url_endpoint: str | None,
        timeout_seconds: float = 20.0,
        transport: httpx.BaseTransport | None = None,
    ) -> None:
        self._public_key = (public_key or "").strip()
        self._private_key = (private_key or "").strip()
        self._url_endpoint = (url_endpoint or "").strip().rstrip("/")
        self._timeout = timeout_seconds
        self._transport = transport

    @property
    def configured(self) -> bool:
        return bool(self._public_key and self._private_key and self._url_endpoint)

    def _require_configured(self) -> None:
        if not self.configured:
            raise ImageProviderNotConfigured(
                "ImageKit is not configured on this server. Set BM_IMAGEKIT_PUBLIC_KEY, "
                "BM_IMAGEKIT_PRIVATE_KEY and BM_IMAGEKIT_URL_ENDPOINT."
            )

    def build_upload_auth(self, *, folder: str) -> UploadAuthPayload:
        """Compute ImageKit's HMAC-SHA1 upload signature using the server-side private key."""
        self._require_configured()
        token = uuid.uuid4().hex
        expire = int(time.time()) + 600
        signature = hmac.new(
            self._private_key.encode(),
            f"{token}{expire}".encode(),
            hashlib.sha1,
        ).hexdigest()
        return UploadAuthPayload(
            public_key=self._public_key,
            upload_url=IMAGEKIT_UPLOAD_URL,
            token=token,
            expire=expire,
            signature=signature,
            folder=folder,
        )

    def upload_image(
        self,
        *,
        data: bytes,
        filename: str,
        mime_type: str,
        folder: str,
    ) -> UploadedImageAsset:
        self._require_configured()
        safe_name = safe_image_filename(filename, mime_type=mime_type)
        try:
            with httpx.Client(timeout=self._timeout, transport=self._transport) as client:
                response = client.post(
                    IMAGEKIT_UPLOAD_URL,
                    auth=(self._private_key, ""),
                    data={
                        "fileName": safe_name,
                        "folder": folder,
                        "useUniqueFileName": "true",
                    },
                    files={"file": (safe_name, data, mime_type)},
                )
        except httpx.HTTPError as exc:
            raise ImageProviderError("Could not reach ImageKit to upload the image.") from exc

        if response.status_code not in (200, 201):
            raise ImageProviderError(f"ImageKit rejected the upload (HTTP {response.status_code}).")

        body = response.json()
        file_id = str(body.get("fileId") or "").strip()
        file_path = str(body.get("filePath") or "").strip()
        url = str(body.get("url") or "").strip()
        if not file_id or not url:
            raise ImageProviderError("ImageKit returned an incomplete upload response.")

        # ImageKit's default upload response returns a named transform (`tr:n-ik_ml_thumbnail`)
        # that HTTP 400s on accounts without that preset. Use an inline resize transform instead
        # so thumbnails load out of the box on any ImageKit Free-plan account.
        sep = "&" if "?" in url else "?"
        thumbnail_url = f"{url}{sep}tr=w-320,h-320,c-at_max"
        # ImageKit returns fileType="image" rather than the concrete codec; store the verified
        # magic-byte format (jpeg/png/webp) so metadata stays accurate.
        fmt_raw = body.get("fileType")
        image_format = (
            str(fmt_raw)[:16]
            if fmt_raw and str(fmt_raw).lower() not in ("image", "non-image")
            else mime_type.split("/", 1)[-1][:16]
        )
        width_val = body.get("width")
        height_val = body.get("height")
        size_val = body.get("size")
        return UploadedImageAsset(
            provider=self.provider_name,
            file_id=file_id,
            file_path=file_path or f"{folder}/{safe_name}",
            url=url,
            thumbnail_url=thumbnail_url,
            image_format=image_format,
            mime_type=mime_type,
            width=int(width_val) if isinstance(width_val, int) and width_val > 0 else None,
            height=int(height_val) if isinstance(height_val, int) and height_val > 0 else None,
            size_bytes=int(size_val) if isinstance(size_val, int) and size_val > 0 else len(data),
        )

    def delete_image(self, *, file_id: str) -> None:
        self._require_configured()
        try:
            with httpx.Client(timeout=self._timeout, transport=self._transport) as client:
                response = client.delete(
                    f"{IMAGEKIT_API_BASE}/files/{file_id}",
                    auth=(self._private_key, ""),
                )
        except httpx.HTTPError as exc:
            raise ImageProviderError("Could not reach ImageKit to delete the image.") from exc

        # 404 means the remote file is already absent; safe to remove the DB record.
        if response.status_code in (200, 204, 404):
            return
        raise ImageProviderError(
            f"ImageKit refused to delete the image (HTTP {response.status_code})."
        )


def build_image_provider(settings: Settings) -> ProductImageProvider:
    return ImageKitProvider(
        public_key=settings.imagekit_public_key,
        private_key=(
            settings.imagekit_private_key.get_secret_value()
            if settings.imagekit_private_key is not None
            else None
        ),
        url_endpoint=settings.imagekit_url_endpoint,
    )
