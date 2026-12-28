"""Product image management backed by ImageKit and PostgreSQL metadata.

Every product image belongs to one canonical `products.id` and one `business_id`.
Stock and Inventory both read and write through this single service.
"""

from __future__ import annotations

import contextlib
import uuid
from dataclasses import dataclass
from datetime import datetime

from sqlalchemy import delete, func, insert, select
from sqlalchemy.orm import Session

from bm.config import Settings
from bm.domain.audit import service as audit
from bm.domain.audit.service import AuditAction
from bm.domain.auth.permissions import Permission
from bm.domain.shared.context import AuthContext
from bm.domain.shared.errors import DomainError, ErrorCode, NotFound, ValidationFailed
from bm.infra.db.models.catalog import Product, ProductImage
from bm.infra.imagekit import (
    ALLOWED_IMAGE_MIME_TYPES,
    ImageProviderError,
    ImageProviderNotConfigured,
    ProductImageProvider,
    UploadAuthPayload,
    build_image_provider,
    detect_image_mime,
    normalize_folder,
)

MAX_IMAGES_PER_PRODUCT = 20


class ImageServiceUnavailable(DomainError):
    code = ErrorCode.SERVICE_UNAVAILABLE
    status_code = 503
    default_message = "Image hosting is not configured or temporarily unavailable."


@dataclass(frozen=True, slots=True)
class ProductImageView:
    id: uuid.UUID
    product_id: uuid.UUID
    provider: str
    provider_file_id: str
    provider_file_path: str
    url: str
    thumbnail_url: str | None
    image_format: str | None
    mime_type: str
    width: int | None
    height: int | None
    size_bytes: int
    display_order: int
    created_at: datetime


@dataclass(frozen=True, slots=True)
class ProductImageSummary:
    image_count: int
    primary_image_url: str | None


class ProductImageService:
    def __init__(
        self,
        session: Session,
        settings: Settings,
        provider: ProductImageProvider | None = None,
    ) -> None:
        self._session = session
        self._settings = settings
        self._provider = provider or build_image_provider(settings)

    @property
    def configured(self) -> bool:
        return self._provider.configured

    def _require_product(self, ctx: AuthContext, product_id: uuid.UUID) -> Product:
        product = self._session.execute(
            select(Product).where(
                Product.id == product_id,
                Product.business_id == ctx.business_id,
            )
        ).scalar_one_or_none()
        if product is None:
            raise NotFound("That product does not exist.")
        return product

    def list_images(self, ctx: AuthContext, product_id: uuid.UUID) -> list[ProductImageView]:
        ctx.require(Permission.CATALOG_READ)
        self._require_product(ctx, product_id)
        rows = (
            self._session.execute(
                select(ProductImage)
                .where(
                    ProductImage.business_id == ctx.business_id,
                    ProductImage.product_id == product_id,
                )
                .order_by(ProductImage.display_order, ProductImage.created_at, ProductImage.id)
                .limit(MAX_IMAGES_PER_PRODUCT)
            )
            .scalars()
            .all()
        )
        return [self._to_view(row) for row in rows]

    def summaries_for_products(
        self, ctx: AuthContext, product_ids: list[uuid.UUID]
    ) -> dict[uuid.UUID, ProductImageSummary]:
        """Single-query summary of image counts and first thumbnail for list views."""
        ctx.require(Permission.CATALOG_READ)
        unique_ids = list(dict.fromkeys(product_ids))
        if not unique_ids:
            return {}
        rows = self._session.execute(
            select(
                ProductImage.product_id,
                ProductImage.url,
                ProductImage.thumbnail_url,
            )
            .where(
                ProductImage.business_id == ctx.business_id,
                ProductImage.product_id.in_(unique_ids),
            )
            .order_by(
                ProductImage.product_id,
                ProductImage.display_order,
                ProductImage.created_at,
                ProductImage.id,
            )
        ).all()
        counts: dict[uuid.UUID, int] = {}
        first_url: dict[uuid.UUID, str] = {}
        for product_id, url, thumb in rows:
            counts[product_id] = counts.get(product_id, 0) + 1
            if product_id not in first_url:
                first_url[product_id] = thumb or url
        return {
            pid: ProductImageSummary(image_count=counts[pid], primary_image_url=first_url[pid])
            for pid in counts
        }

    def upload_auth(self, ctx: AuthContext, product_id: uuid.UUID) -> UploadAuthPayload:
        ctx.require(Permission.CATALOG_WRITE)
        self._require_product(ctx, product_id)
        folder = normalize_folder(self._settings.imagekit_folder, ctx.business_id, product_id)
        try:
            return self._provider.build_upload_auth(folder=folder)
        except ImageProviderNotConfigured as exc:
            raise ImageServiceUnavailable(str(exc)) from exc

    def upload_image(
        self,
        ctx: AuthContext,
        product_id: uuid.UUID,
        *,
        data: bytes,
        filename: str,
        declared_mime_type: str | None = None,
    ) -> ProductImageView:
        ctx.require(Permission.CATALOG_WRITE)
        self._require_product(ctx, product_id)

        if not data:
            raise ValidationFailed({"file": "Choose an image file to upload."})
        if len(data) > self._settings.product_image_max_bytes:
            raise ValidationFailed(
                {"file": f"Image must be {self._settings.product_image_max_mb} MB or smaller."}
            )
        detected = detect_image_mime(data)
        if detected is None or detected not in ALLOWED_IMAGE_MIME_TYPES:
            raise ValidationFailed({"file": "Only JPEG, PNG and WebP images are supported."})
        if (
            declared_mime_type
            and declared_mime_type in ALLOWED_IMAGE_MIME_TYPES
            and declared_mime_type != detected
        ):
            raise ValidationFailed({"file": "File contents do not match the declared image type."})

        existing_count = int(
            self._session.execute(
                select(func.count())
                .select_from(ProductImage)
                .where(
                    ProductImage.business_id == ctx.business_id,
                    ProductImage.product_id == product_id,
                )
            ).scalar_one()
        )
        if existing_count >= MAX_IMAGES_PER_PRODUCT:
            raise ValidationFailed(
                {"file": f"At most {MAX_IMAGES_PER_PRODUCT} images are allowed per product."}
            )

        folder = normalize_folder(self._settings.imagekit_folder, ctx.business_id, product_id)
        try:
            asset = self._provider.upload_image(
                data=data,
                filename=filename,
                mime_type=detected,
                folder=folder,
            )
        except ImageProviderNotConfigured as exc:
            raise ImageServiceUnavailable(str(exc)) from exc
        except ImageProviderError as exc:
            raise ImageServiceUnavailable(str(exc)) from exc

        next_order = (
            int(
                self._session.execute(
                    select(func.coalesce(func.max(ProductImage.display_order), -1)).where(
                        ProductImage.business_id == ctx.business_id,
                        ProductImage.product_id == product_id,
                    )
                ).scalar_one()
            )
            + 1
        )
        image_id = uuid.uuid4()
        try:
            self._session.execute(
                insert(ProductImage).values(
                    id=image_id,
                    business_id=ctx.business_id,
                    product_id=product_id,
                    provider=asset.provider,
                    provider_file_id=asset.file_id,
                    provider_file_path=asset.file_path,
                    url=asset.url,
                    thumbnail_url=asset.thumbnail_url,
                    format=asset.image_format,
                    mime_type=asset.mime_type,
                    width=asset.width,
                    height=asset.height,
                    size_bytes=asset.size_bytes,
                    display_order=next_order,
                    created_by_user_id=ctx.user_id,
                )
            )
            self._session.flush()
        except Exception:
            # Clean up remote asset so a DB write failure never leaves an orphan file.
            with contextlib.suppress(ImageProviderError):
                self._provider.delete_image(file_id=asset.file_id)
            raise

        audit.record_for(
            self._session,
            ctx,
            action=AuditAction.PRODUCT_IMAGE_ADDED,
            entity_type="product",
            entity_id=product_id,
            after={
                "image_id": str(image_id),
                "provider": asset.provider,
                "file_id": asset.file_id,
                "size_bytes": asset.size_bytes,
            },
        )
        row = self._session.execute(
            select(ProductImage).where(ProductImage.id == image_id)
        ).scalar_one()
        return self._to_view(row)

    def delete_image(self, ctx: AuthContext, product_id: uuid.UUID, image_id: uuid.UUID) -> None:
        ctx.require(Permission.CATALOG_WRITE)
        row = self._session.execute(
            select(ProductImage).where(
                ProductImage.id == image_id,
                ProductImage.business_id == ctx.business_id,
                ProductImage.product_id == product_id,
            )
        ).scalar_one_or_none()
        if row is None:
            raise NotFound("That image does not exist.")

        # Delete remotely first so a provider failure leaves the DB row intact for retry.
        try:
            self._provider.delete_image(file_id=row.provider_file_id)
        except ImageProviderNotConfigured as exc:
            raise ImageServiceUnavailable(str(exc)) from exc
        except ImageProviderError as exc:
            raise ImageServiceUnavailable(str(exc)) from exc

        self._session.execute(
            delete(ProductImage).where(
                ProductImage.id == image_id,
                ProductImage.business_id == ctx.business_id,
                ProductImage.product_id == product_id,
            )
        )
        audit.record_for(
            self._session,
            ctx,
            action=AuditAction.PRODUCT_IMAGE_DELETED,
            entity_type="product",
            entity_id=product_id,
            before={
                "image_id": str(row.id),
                "provider": row.provider,
                "file_id": row.provider_file_id,
            },
        )

    @staticmethod
    def _to_view(row: ProductImage) -> ProductImageView:
        return ProductImageView(
            id=row.id,
            product_id=row.product_id,
            provider=row.provider,
            provider_file_id=row.provider_file_id,
            provider_file_path=row.provider_file_path,
            url=row.url,
            thumbnail_url=row.thumbnail_url,
            image_format=row.format,
            mime_type=row.mime_type,
            width=row.width,
            height=row.height,
            size_bytes=int(row.size_bytes),
            display_order=int(row.display_order),
            created_at=row.created_at,
        )
