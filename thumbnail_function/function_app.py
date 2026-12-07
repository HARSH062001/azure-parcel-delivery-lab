import logging
import os
import azure.functions as func
from azure.identity import ManagedIdentityCredential
from azure.data.tables import TableClient
from azure.storage.blob import ContainerClient
from thumbnail import process_job

app = func.FunctionApp()


@app.function_name(name='CreateDeliveryThumbnail')
@app.queue_trigger(arg_name='message', queue_name='photo-jobs', connection='PhotoJobs')
def create_thumbnail(message: func.QueueMessage):
    account = os.environ['PARCEL_STORAGE_ACCOUNT']
    credential = ManagedIdentityCredential(client_id=os.environ['THUMBNAIL_CLIENT_ID'])
    options = dict(connection_timeout=10, read_timeout=20, retry_total=2)
    try:
        with TableClient(f'https://{account}.table.core.windows.net', 'parcels', credential=credential, **options) as table, \
             ContainerClient(f'https://{account}.blob.core.windows.net', 'delivery-photos', credential=credential, **options) as source, \
             ContainerClient(f'https://{account}.blob.core.windows.net', 'delivery-thumbnails', credential=credential, **options) as destination:
            tracking_id = process_job(message.get_body().decode('utf-8'), table, source, destination)
            logging.info('Thumbnail completed for parcel %s', tracking_id)
    except Exception:
        # Do not log message contents, identity tokens, or service response bodies.
        logging.error('Thumbnail processing failed; queue retry requested')
        raise RuntimeError('Thumbnail processing failed') from None
    finally:
        credential.close()
