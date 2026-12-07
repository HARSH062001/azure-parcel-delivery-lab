"""Validated, idempotent processing of committed parcel proof photos."""
import io
import json
import re
import warnings
from PIL import Image

KEY = re.compile(r"(NCL-[0-9]{4,10})/[a-f0-9]{32}\.png")


def process_job(body, table, source, destination):
    job = json.loads(body)
    key = job.get('photo_key', '')
    match = KEY.fullmatch(key) if isinstance(key, str) else None
    if not match or job.get('version') != 1:
        raise ValueError('Invalid thumbnail job schema')
    entity = table.get_entity(partition_key='parcels', row_key=match[1])
    if entity.get('Status') != 'Delivered' or entity.get('PhotoKey') != key:
        raise ValueError('Job does not reference the committed delivery proof')
    blob = source.get_blob_client(key)
    if blob.get_blob_properties().size > 5 * 1024 * 1024:
        raise ValueError('Source image exceeds size limit')
    data = blob.download_blob().readall()
    if len(data) > 5 * 1024 * 1024:
        raise ValueError('Source image exceeds size limit')
    with warnings.catch_warnings():
        warnings.simplefilter('error', Image.DecompressionBombWarning)
        with Image.open(io.BytesIO(data)) as image:
            if image.format != 'PNG' or image.width * image.height > 12_000_000:
                raise ValueError('Invalid source image')
            image.load()
            image = image.convert('RGB')
            image.thumbnail((320, 320))
            output = io.BytesIO()
            image.save(output, format='PNG')
    # Same immutable proof key produces the same output. Retries overwrite only
    # that proof's thumbnail, never the source or another parcel's proof.
    from azure.storage.blob import ContentSettings
    destination.upload_blob(name=key, data=output.getvalue(), overwrite=True,
                            content_settings=ContentSettings(content_type='image/png'))
    return match[1]
