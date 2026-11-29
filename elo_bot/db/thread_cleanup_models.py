from beanie import Document


class DeletedThreadCleanup(Document):
    """Post-deletion effects for the Match whose id keys this record."""
    thread_id: str
    is_final: bool
    clan_tags: list[str]
    player_ids: list[str]

    class Settings:
        name = "deleted_thread_cleanup"
