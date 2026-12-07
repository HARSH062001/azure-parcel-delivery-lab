import io
import json
import unittest
from unittest.mock import Mock
from PIL import Image
from thumbnail_function.thumbnail import process_job


class ThumbnailTests(unittest.TestCase):
    def setUp(self):
        self.key = 'NCL-1005/' + 'a' * 32 + '.png'
        self.table, self.source, self.destination = Mock(), Mock(), Mock()
        self.table.get_entity.return_value = {'Status': 'Delivered', 'PhotoKey': self.key}
        image = io.BytesIO()
        Image.new('RGB', (640, 400), 'white').save(image, format='PNG')
        blob = self.source.get_blob_client.return_value
        blob.get_blob_properties.return_value.size = len(image.getvalue())
        blob.download_blob.return_value.readall.return_value = image.getvalue()

    def process(self, **changes):
        return process_job(json.dumps({'version': 1, 'photo_key': self.key, **changes}),
                           self.table, self.source, self.destination)

    def test_thumbnail_is_bounded_and_duplicate_job_uses_same_key(self):
        for _ in range(2):
            self.assertEqual(self.process(), 'NCL-1005')
        writes = self.destination.upload_blob.call_args_list
        self.assertEqual(len(writes), 2)
        for write in writes:
            self.assertEqual(write.kwargs['name'], self.key)
            self.assertTrue(write.kwargs['overwrite'])
            with Image.open(io.BytesIO(write.kwargs['data'])) as image:
                self.assertEqual(image.size, (320, 200))

    def test_uncommitted_or_mismatched_proof_cannot_be_processed(self):
        for entity in ({'Status': 'Out for delivery', 'PhotoKey': self.key},
                       {'Status': 'Delivered', 'PhotoKey': 'different'}):
            self.table.get_entity.return_value = entity
            with self.assertRaises(ValueError):
                self.process()
        self.source.get_blob_client.assert_not_called()
        self.destination.upload_blob.assert_not_called()

    def test_invalid_key_and_oversized_source_are_rejected(self):
        for key in ('../secret', 'NCL-1005/not-a-generated-key.png', 42):
            with self.assertRaises(ValueError):
                self.process(photo_key=key)
        self.table.get_entity.assert_not_called()
        self.source.get_blob_client.return_value.get_blob_properties.return_value.size = 6 * 1024 * 1024
        with self.assertRaises(ValueError):
            self.process()
        self.destination.upload_blob.assert_not_called()
