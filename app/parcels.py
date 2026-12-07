"""Role- and ownership-enforced parcel routes. No direct browser storage credentials."""
import io
import re
import secrets
import time
import warnings
from datetime import datetime, timezone
from functools import wraps
from uuid import UUID, uuid4

from azure.core.exceptions import (
    AzureError, HttpResponseError, ResourceExistsError,
    ResourceModifiedError, ResourceNotFoundError,
)
from flask import Blueprint, Response, abort, current_app, g, redirect, render_template, request, session, url_for
from PIL import Image, UnidentifiedImageError

from .storage import AzureParcelStore

bp = Blueprint("parcels", __name__)
MAX_PHOTO_BYTES = 5 * 1024 * 1024
MAX_PIXELS = 12_000_000


def now():
    return datetime.now(timezone.utc).isoformat()


def staff(*roles):
    def decorate(function):
        @wraps(function)
        def protected(*args, **kwargs):
            user = session.get("user")
            if not user or user.get("expires", 0) <= time.time():
                session.clear()
                abort(401, "Sign in again to access parcels.")
            if not set(user.get("roles", [])).intersection(roles):
                abort(403, "Your application role does not permit this action.")
            g.user = user
            if request.method == "POST":
                expected = session.get("csrf")
                supplied = request.form.get("csrf", "")
                if not expected or not secrets.compare_digest(expected, supplied):
                    abort(400, "Form expired. Reload the page and try again.")
            return function(*args, **kwargs)
        return protected
    return decorate


def roster():
    result = {}
    for key, label in (("RILEY_OBJECT_ID", "Parcel Riley"), ("ALEX_OBJECT_ID", "Parcel Alex")):
        value = current_app.config.get(key, "").strip()
        if not value:
            continue
        try:
            normalized = str(UUID(value))
        except ValueError:
            abort(503, "Driver Object IDs in the local configuration must be valid UUIDs.")
        result[normalized] = label
    if len(result) != 2:
        abort(503, "Configure two distinct driver Object IDs for Riley and Alex before creating parcels.")
    return result


def store():
    if "parcel_store" not in current_app.extensions:
        account = current_app.config.get("STORAGE_ACCOUNT_NAME", "")
        if not re.fullmatch(r"[a-z0-9]{3,24}", account):
            abort(503, "Configure the parcel storage account name first.")
        current_app.extensions["parcel_store"] = AzureParcelStore(
            account, current_app.config["TENANT_ID"], current_app.config["STORAGE_AUTH_MODE"],
        )
    return current_app.extensions["parcel_store"]


def authorized_parcel(tracking_id):
    if not re.fullmatch(r"NCL-[0-9]{4,10}", tracking_id):
        abort(404)
    entity, etag = store().get(tracking_id)
    if not set(g.user["roles"]).intersection({"Dispatcher", "Support"}):
        if entity["AssignedDriverId"] != g.user["oid"]:
            abort(403, "This parcel is assigned to another driver.")
    return entity, etag


def require_form_etag(etag):
    # Never accept '*' or a user-supplied ETag as an unconditional update.
    if not request.form.get("etag") or request.form["etag"] != etag:
        abort(409, "Parcel changed since this form was loaded. Reload before retrying.")


def safe_photo(file):
    if not file:
        abort(400, "Choose a dummy JPEG or PNG photo.")
    raw = file.stream.read(MAX_PHOTO_BYTES + 1)
    if not raw or len(raw) > MAX_PHOTO_BYTES:
        abort(400, "Photo must be between 1 byte and 5 MB.")
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("error", Image.DecompressionBombWarning)
            with Image.open(io.BytesIO(raw)) as image:
                if image.format not in {"JPEG", "PNG"} or image.width * image.height > MAX_PIXELS:
                    abort(400, "Use a JPEG or PNG of at most 12 megapixels.")
                image.verify()
            with Image.open(io.BytesIO(raw)) as image:
                image.load()
                output = io.BytesIO()
                image.convert("RGB").save(output, format="PNG")
        result = output.getvalue()
        if len(result) > MAX_PHOTO_BYTES:
            abort(400, "Decoded photo is too large. Choose a smaller image.")
        return result
    except (UnidentifiedImageError, OSError, ValueError, Image.DecompressionBombError, Image.DecompressionBombWarning):
        abort(400, "The uploaded file is not a valid supported image.")


@bp.get("/parcels")
@staff("Dispatcher", "Driver", "Support")
def index():
    privileged = set(g.user["roles"]).intersection({"Dispatcher", "Support"})
    items = store().list_parcels(None if privileged else g.user["oid"])
    return render_template("parcels.html", parcels=sorted(items, key=lambda p: p["RowKey"]),
                           drivers=roster() if "Dispatcher" in g.user["roles"] else {})


@bp.post("/parcels")
@staff("Dispatcher")
def create():
    tracking_id = request.form.get("tracking_id", "").strip().upper()
    if not re.fullmatch(r"NCL-[0-9]{4,10}", tracking_id):
        abort(400, "Tracking ID must be NCL- followed by 4 to 10 digits.")
    driver = request.form.get("driver_id", "")
    drivers = roster()
    if driver not in drivers:
        abort(400, "Choose a configured driver.")
    store().create({
        "PartitionKey": "parcels", "RowKey": tracking_id, "Status": "Created",
        "AssignedDriverId": driver, "AssignedDriverName": drivers[driver],
        "CreatedAt": now(), "CreatedBy": g.user["oid"], "PhotoKey": "",
    })
    return redirect(url_for("parcels.detail", tracking_id=tracking_id), code=303)


@bp.get("/parcels/<tracking_id>")
@staff("Dispatcher", "Driver", "Support")
def detail(tracking_id):
    entity, etag = authorized_parcel(tracking_id)
    return render_template("parcel.html", parcel=entity, etag=etag)


@bp.post("/parcels/<tracking_id>/dispatch")
@staff("Dispatcher")
def dispatch(tracking_id):
    entity, etag = authorized_parcel(tracking_id)
    require_form_etag(etag)
    if entity["Status"] != "Created":
        abort(409, "Only a Created parcel can be marked out for delivery.")
    entity.update(Status="Out for delivery", DispatchedAt=now())
    store().update(entity, etag)
    return redirect(url_for("parcels.detail", tracking_id=tracking_id), code=303)


@bp.post("/parcels/<tracking_id>/deliver")
@staff("Driver")
def deliver(tracking_id):
    entity, etag = authorized_parcel(tracking_id)
    # Even a multi-role user must be the assigned driver to complete delivery.
    if entity["AssignedDriverId"] != g.user["oid"]:
        abort(403, "Only the assigned driver can complete delivery.")
    require_form_etag(etag)
    if entity["Status"] != "Out for delivery":
        abort(409, "Parcel must be out for delivery before completion.")
    image = safe_photo(request.files.get("photo"))
    key = f"{tracking_id}/{uuid4().hex}.png"
    storage = store()
    storage.upload_photo(key, image)
    entity.update(Status="Delivered", PhotoKey=key, DeliveredAt=now(), DeliveredBy=g.user["oid"])
    try:
        storage.update(entity, etag)
    except HttpResponseError as error:
        # A definitive ETag rejection cannot have committed our write. Timeouts
        # are ambiguous: retain the photo for reconciliation instead of deleting it.
        if error.status_code == 412 or isinstance(error, ResourceModifiedError):
            try:
                storage.delete_photo(key)
            except AzureError:
                current_app.logger.warning("Orphan photo cleanup needed for parcel %s", tracking_id)
        raise
    if current_app.config.get("PHOTO_JOBS_ENABLED"):
        try:
            storage.enqueue_thumbnail(key)
        except AzureError:
            # The delivery is already committed. An operator can requeue its
            # immutable PhotoKey; never report delivery failure or roll it back.
            current_app.logger.warning("Thumbnail enqueue needs retry for parcel %s", tracking_id)
    return redirect(url_for("parcels.detail", tracking_id=tracking_id), code=303)


@bp.get("/parcels/<tracking_id>/photo")
@staff("Dispatcher", "Driver", "Support")
def photo(tracking_id):
    entity, _ = authorized_parcel(tracking_id)
    key = entity.get("PhotoKey", "")
    if not re.fullmatch(re.escape(tracking_id) + r"/[a-f0-9]{32}\.png", key):
        abort(404)
    return Response(store().read_photo(key), mimetype="image/png",
                    headers={"Content-Disposition": 'inline; filename="delivery-proof.png"'})


@bp.get("/parcels/<tracking_id>/thumbnail")
@staff("Dispatcher", "Driver", "Support")
def thumbnail(tracking_id):
    entity, _ = authorized_parcel(tracking_id)
    key = entity.get("PhotoKey", "")
    if not re.fullmatch(re.escape(tracking_id) + r"/[a-f0-9]{32}\.png", key):
        abort(404)
    return Response(store().read_thumbnail(key), mimetype="image/png",
                    headers={"Content-Disposition": 'inline; filename="delivery-thumbnail.png"'})


@bp.errorhandler(AzureError)
def storage_error(error):
    if isinstance(error, ResourceNotFoundError):
        status, message = 404, "Parcel, photo or configured storage resource was not found."
    elif isinstance(error, (ResourceExistsError, ResourceModifiedError)) or getattr(error, "status_code", None) == 412:
        status, message = 409, "Parcel already exists or changed. Reload and check its state before retrying."
    else:
        status, message = 503, "Storage access failed. Check developer login, scoped data roles and storage configuration."
    return render_template("parcel_error.html", message=message), status
