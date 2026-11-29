from time import time
from typing import Annotated, Literal

from beanie import Document, PydanticObjectId
from pydantic import BaseModel, ConfigDict, Field

from .auditlog_models import DiscordId
from elo_bot.db.fingerprint_types import ImageAttachment


class SubmissionAcceptance(BaseModel):
    model_config = ConfigDict(frozen=True)
    phase: Literal["accepting", "accepted"] = "accepting"
    reviewer_id: DiscordId
    base_id: PydanticObjectId
    quality: str
    note: str
    builder_id: DiscordId | None
    accepted_builder_id: DiscordId | None
    expiration_date: float


class SubmissionRejection(BaseModel):
    model_config = ConfigDict(frozen=True)
    phase: Literal["rejected"] = "rejected"
    reviewer_id: DiscordId
    reason: str


type SubmissionResolution = Annotated[
    SubmissionAcceptance | SubmissionRejection, Field(discriminator="phase"),
]


# Background recovery stops retrying Discord delivery after this; the saved decision never expires.
DELIVERY_RETRY_SECONDS = 24 * 60 * 60


class SubmissionDelivery(BaseModel):
    retry_until: float | None = None
    review_published: bool = False
    notification_claim: str | None = None
    notification_claim_expires: float = 0
    notification_attempted_at: float | None = None
    notification_fallback: bool = False
    notification_message_id: DiscordId | None = None


class PendingBaseSubmission(Document):
    id: DiscordId = Field(alias="_id")
    link: str
    image_url: str
    image_attachment: ImageAttachment | None = None
    review_channel_id: DiscordId | None = None
    submitter_id: DiscordId
    submitter_display: str
    builder_id: DiscordId | None = None
    builder_display: str
    district: str
    proposed_quality: str
    reason: str | None = None
    resolution: SubmissionResolution | None = None
    resolution_delivery: SubmissionDelivery | None = None

    async def claim_resolution(self, resolution: SubmissionResolution) -> bool:
        delivery = SubmissionDelivery(retry_until=time() + DELIVERY_RETRY_SECONDS)
        result = await self.get_pymongo_collection().update_one(
            {"_id": self.id, "resolution": None},
            {"$set": {"resolution": resolution.model_dump(), "resolution_delivery": delivery.model_dump()}},
        )
        if result.matched_count == 0:
            return False
        self.resolution = resolution
        self.resolution_delivery = delivery
        return True

    async def complete_acceptance(self, resolution: SubmissionAcceptance) -> bool:
        fields = {"resolution.phase": "accepted"}
        delivery = self.resolution_delivery
        if delivery is None:
            delivery = SubmissionDelivery(retry_until=time() + DELIVERY_RETRY_SECONDS)
            fields["resolution_delivery"] = delivery.model_dump()
        result = await self.get_pymongo_collection().update_one(
            {"_id": self.id, "resolution.phase": "accepting", "resolution.base_id": resolution.base_id},
            {"$set": fields},
        )
        if result.matched_count == 0:
            return False
        self.resolution = resolution.model_copy(update={"phase": "accepted"})
        self.resolution_delivery = delivery
        return True

    async def update_delivery(self, *, expected: dict, **fields) -> bool:
        delivery = self.resolution_delivery
        if delivery is None:
            return False
        prefix = "resolution_delivery."
        result = await self.get_pymongo_collection().update_one(
            {"_id": self.id, "resolution.phase": self.resolution.phase,
             **{prefix + key: value for key, value in expected.items()}},
            {"$set": {prefix + key: value for key, value in fields.items()}},
        )
        if result.matched_count != 1:
            return False
        self.resolution_delivery = delivery.model_copy(update=fields)
        return True

    async def reject_duplicate_acceptance(
        self, resolution: SubmissionAcceptance, rejection: SubmissionRejection,
    ) -> bool:
        result = await self.get_pymongo_collection().update_one(
            {"_id": self.id, "resolution.phase": "accepting", "resolution.base_id": resolution.base_id},
            {"$set": {"resolution": rejection.model_dump()}},
        )
        if result.matched_count == 0:
            return False
        self.resolution = rejection
        return True

    class Settings:
        name = "pending_base_submissions"
        use_state_management = True


__all__ = ["PendingBaseSubmission", "SubmissionAcceptance", "SubmissionRejection", "SubmissionResolution"]
