"""Product image endpoints backed by ImageKit Free plan and PostgreSQL metadata."""

from __future__ import annotations

import uuid
from typing import Annotated, Any

from fastapi import APIRouter, Depends, File, UploadFile, status

from bm.api.deps import CurrentContext, ReadSession, SettingsDep, WriteSession, require
from bm.api.v1.schemas.responses import (
    ProductImageListOut,
    ProductImageOut,
    ProductImageUploadAuthOut,
)
from bm.domain.auth.permissions import Permission
from bm.domain.catalog.images import ProductImageService, ProductImageView
from bm.infra.imagekit import ALLOWED_IMAGE_MIME_TYPES

router = APIRouter(prefix="/products/{product_id}/images", tags=["product-images"])


def _image_dict(view: ProductImageView) -> dict[str, Any]:
    return {
        "id": str(view.id),
        "product_id": str(view.product_id),
        "provider": view.provider,
        "url": view.url,
        "thumbnail_url": view.thumbnail_url,
        "format": view.image_format,
        "mime_type": view.mime_type,
        "width": view.width,
        "height": view.height,
        "size_bytes": view.size_bytes,
        "display_order": view.display_order,
        "created_at": view.created_at.isoformat(),
    }


@router.get("", responses={200: {"model": ProductImageListOut}})
def list_product_images(
    product_id: uuid.UUID,
    session: ReadSession,
    settings: SettingsDep,
    ctx: Annotated[CurrentContext, Depends(require(Permission.CATALOG_READ))],
) -> dict[str, Any]:
    service = ProductImageService(session, settings)
    items = service.list_images(ctx, product_id)
    return {
        "items": [_image_dict(item) for item in items],
        "configured": service.configured,
        "max_bytes": settings.product_image_max_bytes,
        "allowed_mime_types": list(ALLOWED_IMAGE_MIME_TYPES),
    }


@router.get("/upload-auth", responses={200: {"model": ProductImageUploadAuthOut}})
def get_product_image_upload_auth(
    product_id: uuid.UUID,
    session: ReadSession,
    settings: SettingsDep,
    ctx: Annotated[CurrentContext, Depends(require(Permission.CATALOG_WRITE))],
) -> dict[str, Any]:
    auth = ProductImageService(session, settings).upload_auth(ctx, product_id)
    return {
        "public_key": auth.public_key,
        "upload_url": auth.upload_url,
        "token": auth.token,
        "expire": auth.expire,
        "signature": auth.signature,
        "folder": auth.folder,
        "max_bytes": settings.product_image_max_bytes,
        "allowed_mime_types": list(ALLOWED_IMAGE_MIME_TYPES),
    }


@router.post(
    "",
    status_code=status.HTTP_201_CREATED,
    responses={201: {"model": ProductImageOut}},
)
def upload_product_image(
    product_id: uuid.UUID,
    session: WriteSession,
    settings: SettingsDep,
    ctx: Annotated[CurrentContext, Depends(require(Permission.CATALOG_WRITE))],
    file: Annotated[UploadFile, File(...)],
) -> dict[str, Any]:
    # Read up to max_bytes + 1 so an oversized payload is rejected cleanly without
    # buffering unbounded memory.
    max_bytes = settings.product_image_max_bytes
    data = file.file.read(max_bytes + 1)
    view = ProductImageService(session, settings).upload_image(
        ctx,
        product_id,
        data=data,
        filename=file.filename or "product.jpg",
        declared_mime_type=file.content_type,
    )
    return _image_dict(view)


@router.delete("/{image_id}", status_code=status.HTTP_204_NO_CONTENT)
def delete_product_image(
    product_id: uuid.UUID,
    image_id: uuid.UUID,
    session: WriteSession,
    settings: SettingsDep,
    ctx: Annotated[CurrentContext, Depends(require(Permission.CATALOG_WRITE))],
) -> None:
    ProductImageService(session, settings).delete_image(ctx, product_id, image_id)
