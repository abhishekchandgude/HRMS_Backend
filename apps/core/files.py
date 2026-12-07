"""Private uploads: documents, receipts, attachments and resumes.

They are stored in the "private" storage (PRIVATE_MEDIA_ROOT, outside MEDIA_ROOT), which no
URL serves. Each module exposes a download action on its own viewset, so the viewset's normal
permission and visibility rules (get_object) decide who may read a file. Serializers render
the file as the API path of that action instead of a public /media/ URL.
"""

import mimetypes
import os

from django.core.files.storage import storages
from django.http import HttpResponse
from django.urls import reverse
from django.utils.http import content_disposition_header
from rest_framework import serializers
from rest_framework.exceptions import NotFound


def private_storage():
    """Storage for private uploads (a callable, so migrations do not pin a path)."""
    return storages["private"]


class PrivateFileField(serializers.FileField):
    """Accepts an upload like FileField; reads as the API path of its download action.

    `download_view` is the URL name of the action (router basename + "-" + url_name).
    `url_kwargs` builds the URL kwargs from the model instance (default: {"pk": pk}).
    """

    def __init__(self, *args, download_view: str, url_kwargs=None, **kwargs):
        self.download_view = download_view
        self.url_kwargs = url_kwargs or (lambda obj: {"pk": obj.pk})
        super().__init__(*args, **kwargs)

    def to_representation(self, value):
        if not value:
            return None
        return reverse(self.download_view, kwargs=self.url_kwargs(value.instance))


class FileNameField(serializers.Field):
    """Read-only original file name of a file field (use with source=<field>)."""

    def __init__(self, **kwargs):
        kwargs["read_only"] = True
        super().__init__(**kwargs)

    def to_representation(self, value):
        return os.path.basename(value.name) if value else None


def file_response(fieldfile, *, as_attachment=False) -> HttpResponse:
    """The file's bytes as a normal (non-streaming) response, so API encryption applies."""
    if not fieldfile:
        raise NotFound("No file is attached.")
    try:
        with fieldfile.open("rb") as fh:
            data = fh.read()
    except FileNotFoundError:
        raise NotFound("The file is missing from storage.")
    name = os.path.basename(fieldfile.name)
    response = HttpResponse(data, content_type=mimetypes.guess_type(name)[0] or "application/octet-stream")
    response["Content-Disposition"] = content_disposition_header(as_attachment, name)
    response["X-Content-Type-Options"] = "nosniff"
    response["Cache-Control"] = "private, no-store"
    return response
