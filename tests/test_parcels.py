import copy
import io
import tempfile
import time
import unittest
from unittest.mock import Mock, patch

from azure.core import MatchConditions
from azure.core.exceptions import HttpResponseError, ResourceExistsError, ResourceModifiedError, ResourceNotFoundError, ServiceRequestError
from azure.data.tables import UpdateMode
from PIL import Image

from app.main import create_app
from app.storage import AzureParcelStore

RILEY = "06b83fc2-d549-469a-957a-c95113675bd9"
ALEX = "3c01e912-bd4e-46c0-838e-46c2914af013"


class FakeStore:
    """Storage boundary fake; enforces create uniqueness and version conflicts."""
    def __init__(self):
        self.rows, self.photos = {}, {}
        self.version = 0
        self.update_failure = None

    def list_parcels(self, driver_id=None):
        return [copy.deepcopy(p) for p in self.rows.values()
                if not driver_id or p["AssignedDriverId"] == driver_id]

    def get(self, key):
        if key not in self.rows:
            raise ResourceNotFoundError("missing")
        return copy.deepcopy(self.rows[key]), str(self.version)

    def create(self, entity):
        if entity["RowKey"] in self.rows:
            raise ResourceExistsError("duplicate")
        self.rows[entity["RowKey"]] = copy.deepcopy(entity)
        self.version += 1

    def update(self, entity, etag):
        if self.update_failure:
            raise self.update_failure
        if etag != str(self.version):
            raise ResourceModifiedError("conflict", status_code=412)
        self.rows[entity["RowKey"]] = copy.deepcopy(entity)
        self.version += 1

    def upload_photo(self, key, data):
        self.photos[key] = data

    def delete_photo(self, key):
        del self.photos[key]

    def read_photo(self, key):
        return self.photos[key]


class ParcelWorkflowTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.app = create_app({
            "TESTING": True, "SECRET_KEY": "test-only", "SESSION_DIRECTORY": self.temp.name,
            "TENANT_ID": "test-tenant", "CLIENT_ID": "test-client",
            "RILEY_OBJECT_ID": RILEY, "ALEX_OBJECT_ID": ALEX,
        })
        self.store = FakeStore()
        self.app.extensions["parcel_store"] = self.store
        self.client = self.app.test_client()

    def tearDown(self):
        self.temp.cleanup()

    def login(self, role, oid="dispatcher"):
        with self.client.session_transaction() as s:
            s.clear()
            s["csrf"] = "form-token"
            s["user"] = {"name": role, "oid": oid, "roles": [role], "expires": time.time() + 1800}

    def post(self, route, **data):
        return self.client.post(route, data={"csrf": "form-token", **data})

    def create(self):
        self.login("Dispatcher")
        return self.post("/parcels", tracking_id="NCL-1001", driver_id=RILEY)

    def dispatch(self):
        self.create()
        return self.post("/parcels/NCL-1001/dispatch", etag=str(self.store.version))

    def image(self):
        buffer = io.BytesIO()
        Image.new("RGB", (8, 8), color="navy").save(buffer, format="PNG")
        buffer.seek(0)
        return buffer, "dummy.png"

    def test_full_flow_and_private_photo(self):
        self.assertEqual(self.dispatch().status_code, 303)
        self.login("Driver", RILEY)
        response = self.post("/parcels/NCL-1001/deliver", etag=str(self.store.version), photo=self.image())
        self.assertEqual(response.status_code, 303)
        self.assertEqual(self.store.rows["NCL-1001"]["Status"], "Delivered")
        self.login("Support", "morgan")
        self.assertIn(b"Delivered", self.client.get("/parcels/NCL-1001").data)
        photo = self.client.get("/parcels/NCL-1001/photo")
        self.assertEqual(photo.status_code, 200)
        self.assertEqual(photo.mimetype, "image/png")
        self.assertEqual(photo.headers["Cache-Control"], "no-store")
        self.client.post("/logout", data={"csrf": "form-token"})
        self.assertEqual(self.client.get("/parcels/NCL-1001/photo").status_code, 401)

    def test_support_cannot_create_dispatch_or_deliver(self):
        self.create()
        before = copy.deepcopy(self.store.rows)
        self.login("Support", "morgan")
        for route in ("/parcels", "/parcels/NCL-1001/dispatch", "/parcels/NCL-1001/deliver"):
            with self.subTest(route=route):
                self.assertEqual(self.post(route, etag=str(self.store.version)).status_code, 403)
        self.assertEqual(self.store.rows, before)
        self.assertEqual(self.store.photos, {})

    def test_queue_submission_occurs_after_commit_and_failure_keeps_delivery(self):
        self.app.config['PHOTO_JOBS_ENABLED'] = True
        self.dispatch()
        self.login('Driver', RILEY)
        def enqueue(key):
            self.assertEqual(self.store.rows['NCL-1001']['Status'], 'Delivered')
            self.assertEqual(self.store.rows['NCL-1001']['PhotoKey'], key)
            raise ServiceRequestError('simulated queue outage')
        self.store.enqueue_thumbnail = Mock(side_effect=enqueue)
        result = self.post('/parcels/NCL-1001/deliver', etag=str(self.store.version), photo=self.image())
        self.assertEqual(result.status_code, 303)
        self.store.enqueue_thumbnail.assert_called_once()
        self.assertEqual(self.store.rows['NCL-1001']['Status'], 'Delivered')

    def test_thumbnail_uses_same_driver_and_anonymous_access_boundary(self):
        self.dispatch()
        self.login('Driver', RILEY)
        self.post('/parcels/NCL-1001/deliver', etag=str(self.store.version), photo=self.image())
        self.store.read_thumbnail = Mock(return_value=b'test-thumbnail')
        self.login('Driver', ALEX)
        self.assertEqual(self.client.get('/parcels/NCL-1001/thumbnail').status_code, 403)
        self.store.read_thumbnail.assert_not_called()
        self.login('Support', 'morgan')
        self.assertEqual(self.client.get('/parcels/NCL-1001/thumbnail').status_code, 200)
        self.client.post('/logout', data={'csrf': 'form-token'})
        self.assertEqual(self.client.get('/parcels/NCL-1001/thumbnail').status_code, 401)

    def test_other_driver_cannot_read_update_or_view_photo(self):
        self.dispatch()
        before = copy.deepcopy(self.store.rows)
        self.login("Driver", ALEX)
        self.assertNotIn(b"NCL-1001", self.client.get("/parcels").data)
        for route in ("/parcels/NCL-1001", "/parcels/NCL-1001/photo"):
            self.assertEqual(self.client.get(route).status_code, 403)
        self.assertEqual(self.post("/parcels/NCL-1001/deliver", etag=str(self.store.version), photo=self.image()).status_code, 403)
        self.assertEqual(self.store.rows, before)
        self.assertFalse(self.store.photos)

    def test_csrf_and_expired_sessions_block_mutations(self):
        self.dispatch()
        self.login("Driver", RILEY)
        self.assertEqual(self.client.post("/parcels/NCL-1001/deliver", data={"csrf": "forged"}).status_code, 400)
        with self.client.session_transaction() as s:
            s["user"] = {**s["user"], "expires": 1}
        self.assertEqual(self.post("/parcels/NCL-1001/deliver").status_code, 401)
        self.assertEqual(self.store.rows["NCL-1001"]["Status"], "Out for delivery")

    def test_invalid_image_then_retry_and_duplicate_submission(self):
        self.dispatch()
        self.login("Driver", RILEY)
        etag = str(self.store.version)
        bad = (io.BytesIO(b"not an image"), "proof.png")
        self.assertEqual(self.post("/parcels/NCL-1001/deliver", etag=etag, photo=bad).status_code, 400)
        self.assertEqual(self.store.rows["NCL-1001"]["Status"], "Out for delivery")
        self.assertFalse(self.store.photos)
        self.assertEqual(self.post("/parcels/NCL-1001/deliver", etag=etag, photo=self.image()).status_code, 303)
        self.assertEqual(self.post("/parcels/NCL-1001/deliver", etag=str(self.store.version), photo=self.image()).status_code, 409)
        self.assertEqual(len(self.store.photos), 1)

    def test_stale_form_and_invalid_transition_do_not_upload(self):
        self.create()
        self.login("Driver", RILEY)
        self.assertEqual(self.post("/parcels/NCL-1001/deliver", etag=str(self.store.version), photo=self.image()).status_code, 409)
        self.store.rows["NCL-1001"]["Status"] = "Out for delivery"
        self.assertEqual(self.post("/parcels/NCL-1001/deliver", etag="old", photo=self.image()).status_code, 409)
        self.assertFalse(self.store.photos)

    def test_conflicting_storage_update_removes_uploaded_orphan(self):
        self.dispatch()
        self.login("Driver", RILEY)
        self.store.update_failure = ResourceModifiedError("conflict", status_code=412)
        self.assertEqual(self.post("/parcels/NCL-1001/deliver", etag=str(self.store.version), photo=self.image()).status_code, 409)
        self.assertFalse(self.store.photos)
        self.assertEqual(self.store.rows["NCL-1001"]["Status"], "Out for delivery")

    def test_ambiguous_timeout_retains_photo_for_reconciliation(self):
        self.dispatch()
        self.login("Driver", RILEY)
        self.store.update_failure = ServiceRequestError("timeout")
        self.assertEqual(self.post("/parcels/NCL-1001/deliver", etag=str(self.store.version), photo=self.image()).status_code, 503)
        self.assertEqual(len(self.store.photos), 1)

    def test_duplicate_creation_and_unconfigured_driver_are_rejected(self):
        self.assertEqual(self.create().status_code, 303)
        self.assertEqual(self.post("/parcels", tracking_id="NCL-1001", driver_id=RILEY).status_code, 409)
        self.assertEqual(self.post("/parcels", tracking_id="NCL-1002", driver_id="arbitrary-id").status_code, 400)

    def test_table_adapter_uses_conditional_update_and_parameterized_query(self):
        with patch("app.storage.TableClient") as table, patch("app.storage.ContainerClient"), patch("app.storage.AzureCliCredential"):
            adapter = AzureParcelStore("testaccount", "test-tenant")
        adapter.update({"PartitionKey": "parcels", "RowKey": "NCL-1001"}, 'W/"version"')
        kwargs = table.return_value.update_entity.call_args.kwargs
        self.assertEqual(kwargs["etag"], 'W/"version"')
        self.assertEqual(kwargs["match_condition"], MatchConditions.IfNotModified)
        self.assertEqual(kwargs["mode"], UpdateMode.REPLACE)
        table.return_value.query_entities.return_value = []
        adapter.list_parcels(RILEY)
        args = table.return_value.query_entities.call_args.kwargs
        self.assertEqual(args["parameters"]["driver"], RILEY)
        self.assertNotIn(RILEY, args["query_filter"])


if __name__ == "__main__":
    unittest.main()
