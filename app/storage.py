"""Storage data access using developer CLI identity or a hosted managed identity."""
from azure.core import MatchConditions
from azure.data.tables import TableClient, UpdateMode
from azure.identity import AzureCliCredential, ManagedIdentityCredential
from azure.storage.blob import ContainerClient, ContentSettings
from azure.storage.queue import QueueClient, TextBase64EncodePolicy
import json


class AzureParcelStore:
    def __init__(self, account, tenant, mode="cli"):
        if mode == "cli":
            credential = AzureCliCredential(tenant_id=tenant)
        elif mode == "managed_identity":
            credential = ManagedIdentityCredential()
        else:
            raise ValueError("Unsupported storage identity mode")
        options = {"connection_timeout": 10, "read_timeout": 20, "retry_total": 1}
        self.table = TableClient(
            endpoint=f"https://{account}.table.core.windows.net", table_name="parcels",
            credential=credential, **options,
        )
        self.photos = ContainerClient(
            account_url=f"https://{account}.blob.core.windows.net", container_name="delivery-photos",
            credential=credential, **options,
        )
        self.thumbnails = ContainerClient(
            account_url=f"https://{account}.blob.core.windows.net", container_name="delivery-thumbnails",
            credential=credential, **options,
        )
        self.jobs = QueueClient(
            account_url=f"https://{account}.queue.core.windows.net", queue_name="photo-jobs",
            credential=credential, message_encode_policy=TextBase64EncodePolicy(), **options,
        )

    def list_parcels(self, driver_id=None):
        query = "PartitionKey eq @partition"
        params = {"partition": "parcels"}
        if driver_id:
            query += " and AssignedDriverId eq @driver"
            params["driver"] = driver_id
        return [dict(entity) for entity in self.table.query_entities(query_filter=query, parameters=params)]

    def get(self, tracking_id):
        entity = self.table.get_entity(partition_key="parcels", row_key=tracking_id)
        return dict(entity), entity.metadata["etag"]

    def create(self, entity):
        self.table.create_entity(entity)

    def update(self, entity, etag):
        self.table.update_entity(
            entity, mode=UpdateMode.REPLACE,
            etag=etag, match_condition=MatchConditions.IfNotModified,
        )

    def upload_photo(self, key, data):
        self.photos.upload_blob(
            name=key, data=data, overwrite=False,
            content_settings=ContentSettings(content_type="image/png"),
        )

    def delete_photo(self, key):
        self.photos.delete_blob(key)

    def read_photo(self, key):
        return self.photos.download_blob(key).readall()

    def enqueue_thumbnail(self, key):
        self.jobs.send_message(json.dumps({'version': 1, 'photo_key': key}))

    def read_thumbnail(self, key):
        return self.thumbnails.download_blob(key).readall()
