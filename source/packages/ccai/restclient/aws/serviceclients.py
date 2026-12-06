"""
    .. module:: serviceclients
    :platform: Darwin, Linux, Unix, Windows
    :synopsis: The EC2, S3, Route53, FSx and SSM clients.

    Method and keyword names match ``boto3``'s, because consumer code already
    calls them that way — ``describe_vpcs(Filters=[...])``,
    ``head_bucket(Bucket=...)``, ``get_parameter(Name=...)``.

    .. moduleauthor:: Myron Walker <myron.walker@gmail.com>
"""

__author__ = "Myron Walker"
__copyright__ = "Copyright 2026, Code Craft AI LLC"
__credits__ = []


import base64
import hashlib
import json
import os

from typing import Any, Dict, List, NoReturn, Optional, Tuple
import urllib.parse
import xml.etree.ElementTree as ElementTree

from ccai.errors.exceptions import SemanticError
from ccai.restclient.base.aspectsrest import (
    ActionPattern,
    AspectsRest,
    DEFAULT_REST_ASPECTS,
)

from ccai.restclient.aws.awserror import ClientError
from ccai.restclient.aws.awstransport import AwsTransport, endpoint_for
from ccai.restclient.aws.ec2names import (
    EC2_OPERATIONS,
    EC2_REQUEST_LISTS,
    EC2_REQUEST_MEMBERS,
    EC2_RESPONSE_LISTS,
    EC2_RESPONSE_MEMBERS,
)
from ccai.restclient.aws.querycodec import (
    decode_response,
    decode_shaped_response,
    flatten_params,
    rename_request_members,
    strip_namespace,
)


EC2_API_VERSION = "2016-11-15"

ROUTE53_API_VERSION = "2013-04-01"

# JSON 1.1 services name the operation in a header, qualified by a target
# prefix that differs per service.
SSM_TARGET_PREFIX = "AmazonSSM"

FSX_TARGET_PREFIX = "AWSSimbaAPIService_v20180301"

S3_XML_NAMESPACE = "http://s3.amazonaws.com/doc/2006-03-01/"

# S3 rejects a DeleteObjects request naming more keys than this.
S3_DELETE_OBJECTS_MAX = 1000

# The two states a bucket's versioning can be put into; a bucket that was
# never versioned cannot be returned to "unversioned".
S3_VERSIONING_STATUSES = ("Enabled", "Suspended")


class Ec2Client:
    """
        The EC2 client, speaking the Query protocol.

        Every operation is a form-encoded POST naming ``Action``; the response
        shape mapping lives in :mod:`querycodec`.
    """

    def __init__(self, *, transport: AwsTransport,
                 endpoint: Optional[str] = None) -> None:
        """
            Construct an Ec2Client.

            :param transport: The shared :class:`AwsTransport`.
            :param endpoint: Optional endpoint override.
        """
        self._transport = transport
        if endpoint is not None:
            self._endpoint = endpoint.rstrip("/")
        else:
            self._endpoint = endpoint_for(service="ec2",
                                          region=transport.region)
        return

    @property
    def endpoint(self) -> str:
        """
            Return the endpoint this client addresses.

            :returns: The endpoint URL.
        """
        rtnval = self._endpoint
        return rtnval

    def call(self, action: str, **kwargs: Any) -> Dict[str, Any]:
        """
            Invoke one EC2 action.

            EC2 does not put the botocore member names on the wire, and the
            wire name of a member depends on the shape it belongs to.  For an
            action listed in :data:`EC2_OPERATIONS` the request members are
            sent under their wire names (``Filters`` as ``Filter.N``,
            ``Values`` as ``Value.M``, ``InstanceIds`` as ``InstanceId.N``)
            and the response members are read back under their botocore names
            (``<instanceState>`` as ``State``, ``<ipAddress>`` as
            ``PublicIpAddress``).

            An action that is NOT listed is still sent, with the parameter
            names exactly as the caller spelled them and the response named
            by the mechanical rule of :mod:`querycodec`; add it to
            ``development/generate-ec2-names`` to have it renamed.

            :param action: The action name, e.g. ``DescribeVpcs``.
            :param kwargs: The action parameters, in botocore spelling.

            :returns: The decoded response.
        """
        request_shape, response_shape = EC2_OPERATIONS.get(action,
                                                           (None, None))

        wire_kwargs = rename_request_members(
            kwargs, request_shape, members=EC2_REQUEST_MEMBERS,
            lists=EC2_REQUEST_LISTS)

        params = flatten_params(wire_kwargs)
        params["Action"] = action
        params["Version"] = EC2_API_VERSION

        body = urllib.parse.urlencode(sorted(params.items())).encode("utf-8")

        response = self._transport.send(
            service="ec2", method="POST", url=self._endpoint, body=body,
            headers={"content-type":
                     "application/x-www-form-urlencoded; charset=utf-8"})

        self._transport.raise_for_status(response=response, method="POST",
                                         url=self._endpoint)

        if response_shape is None:
            rtnval = self._transport.decode_xml(response=response)
            return rtnval

        rtnval = decode_shaped_response(
            getattr(response, "text", ""), response_shape,
            members=EC2_RESPONSE_MEMBERS, lists=EC2_RESPONSE_LISTS)
        return rtnval

    def __getattr__(self, name: str) -> Any:
        """
            Expose every EC2 action as a snake_case method.

            botocore generates its methods from the service model; doing the
            same by name here means an operation this package has never been
            told about still works, rather than needing a new stub for each.

            :param name: The snake_case operation name.

            :returns: A callable invoking that action.
        """
        if name.startswith("_") is True:
            raise AttributeError(name)

        action = "".join(part.title() for part in name.split("_"))

        def _invoke(**kwargs: Any) -> Dict[str, Any]:
            return self.call(action, **kwargs)

        return _invoke


class S3Client:
    """
        The S3 client, speaking REST-XML.

        Only the operations the provisioning venue uses are implemented: the
        bucket lifecycle and tagging, bucket versioning, and the version
        listing and batch delete needed to empty a (versioned) bucket before
        it is deleted.
    """

    def __init__(self, *, transport: AwsTransport,
                 endpoint: Optional[str] = None) -> None:
        """
            Construct an S3Client.

            :param transport: The shared :class:`AwsTransport`.
            :param endpoint: Optional endpoint override.
        """
        self._transport = transport
        if endpoint is not None:
            self._endpoint = endpoint.rstrip("/")
        else:
            self._endpoint = endpoint_for(service="s3",
                                          region=transport.region)
        return

    @property
    def endpoint(self) -> str:
        """
            Return the endpoint this client addresses.

            :returns: The endpoint URL.
        """
        rtnval = self._endpoint
        return rtnval

    def _call(self, *, method: str, path: str,
              params: Optional[Dict[str, Any]] = None,
              body: Optional[bytes] = None,
              headers: Optional[Dict[str, str]] = None) -> Any:
        """
            Perform one S3 request.

            :returns: The raw response.
        """
        url = "{}{}".format(self._endpoint, path)

        response = self._transport.send(service="s3", method=method,
                                        url=url, params=params, body=body,
                                        headers=headers)

        self._transport.raise_for_status(response=response, method=method,
                                         url=url)
        return response

    def head_bucket(self, *, Bucket: str) -> Dict[str, Any]:
        """
            Check that a bucket exists and is reachable.

            :param Bucket: The bucket name.

            :returns: A response-metadata dict.

            :raises: :class:`ClientError` with code ``"404"`` when absent —
                which the caller recovers — and any other code otherwise,
                which it must not.
        """
        response = self._call(method="HEAD",
                              path="/{}".format(Bucket))

        rtnval = {"ResponseMetadata": {
            "HTTPStatusCode": getattr(response, "status_code", 200)}}
        return rtnval

    def create_bucket(self, *, Bucket: str,
                      CreateBucketConfiguration: Optional[
                          Dict[str, Any]] = None) -> Dict[str, Any]:
        """
            Create a bucket.

            :param Bucket: The bucket name.
            :param CreateBucketConfiguration: Optional configuration carrying
                ``LocationConstraint``.  us-east-1 must NOT carry one — S3
                rejects the request if it does, which is why this is optional
                rather than always sent.

            :returns: A dict carrying the bucket location.
        """
        body = None
        headers = None
        if CreateBucketConfiguration is not None:
            constraint = CreateBucketConfiguration.get("LocationConstraint",
                                                       None)
            if constraint is not None:
                body = (
                    '<CreateBucketConfiguration '
                    'xmlns="http://s3.amazonaws.com/doc/2006-03-01/">'
                    "<LocationConstraint>{}</LocationConstraint>"
                    "</CreateBucketConfiguration>".format(constraint)
                ).encode("utf-8")
                headers = {"content-type": "application/xml"}

        self._call(method="PUT", path="/{}".format(Bucket), body=body,
                   headers=headers)

        rtnval = {"Location": "/{}".format(Bucket)}
        return rtnval

    def delete_bucket(self, *, Bucket: str) -> Dict[str, Any]:
        """
            Delete a bucket.

            :param Bucket: The bucket name.

            :returns: A response-metadata dict.
        """
        response = self._call(method="DELETE", path="/{}".format(Bucket))

        rtnval = {"ResponseMetadata": {
            "HTTPStatusCode": getattr(response, "status_code", 204)}}
        return rtnval

    def list_buckets(self, **kwargs: Any) -> Dict[str, Any]:
        """
            List every bucket the credential can see.

            :returns: A dict carrying ``Buckets``, each with a ``Name``.
        """
        response = self._call(method="GET", path="/")

        names: List[Dict[str, Any]] = []

        text = getattr(response, "text", "")
        if text is not None and len(text.strip()) > 0:
            try:
                root = ElementTree.fromstring(text)
            except ElementTree.ParseError:
                root = None

            if root is not None:
                for element in root.iter():
                    if strip_namespace(element.tag) != "Bucket":
                        continue
                    for child in element:
                        if strip_namespace(child.tag) != "Name":
                            continue
                        if child.text is None:
                            continue
                        names.append({"Name": child.text.strip()})
                        break

        rtnval = {"Buckets": names}
        return rtnval

    def get_bucket_tagging(self, *, Bucket: str) -> Dict[str, Any]:
        """
            Read a bucket's tag set.

            :param Bucket: The bucket name.

            :returns: A dict carrying ``TagSet``.

            :raises: :class:`ClientError` with code ``NoSuchTagSet`` when the
                bucket has no tags — S3 treats "no tags" as an error rather
                than an empty set, and callers recover that one code.
        """
        response = self._call(method="GET", path="/{}".format(Bucket),
                              params={"tagging": ""})

        tags: List[Dict[str, Any]] = []

        text = getattr(response, "text", "")
        if text is not None and len(text.strip()) > 0:
            try:
                root = ElementTree.fromstring(text)
            except ElementTree.ParseError:
                root = None

            if root is not None:
                for element in root.iter():
                    if strip_namespace(element.tag) != "Tag":
                        continue
                    entry: Dict[str, Any] = {}
                    for child in element:
                        entry[strip_namespace(child.tag)] = (
                            child.text or "").strip()
                    tags.append(entry)

        rtnval = {"TagSet": tags}
        return rtnval

    def put_bucket_tagging(self, *, Bucket: str,
                           Tagging: Dict[str, Any]) -> Dict[str, Any]:
        """
            Replace a bucket's tag set.

            :param Bucket: The bucket name.
            :param Tagging: A dict carrying ``TagSet``.

            :returns: A response-metadata dict.
        """
        entries = Tagging.get("TagSet", []) or []

        rendered = "".join(
            "<Tag><Key>{}</Key><Value>{}</Value></Tag>".format(
                _escape(str(entry.get("Key", ""))),
                _escape(str(entry.get("Value", ""))))
            for entry in entries)

        body = ('<Tagging xmlns="http://s3.amazonaws.com/doc/2006-03-01/">'
                "<TagSet>{}</TagSet></Tagging>".format(rendered)
                ).encode("utf-8")

        response = self._call(method="PUT", path="/{}".format(Bucket),
                              params={"tagging": ""}, body=body,
                              headers={"content-type": "application/xml"})

        rtnval = {"ResponseMetadata": {
            "HTTPStatusCode": getattr(response, "status_code", 204)}}
        return rtnval

    def put_bucket_versioning(self, *, Bucket: str,
                              VersioningConfiguration: Dict[str, Any],
                              aspects: AspectsRest = DEFAULT_REST_ASPECTS
                              ) -> Dict[str, Any]:
        """
            Turn a bucket's versioning on (``Enabled``) or off
            (``Suspended``).

            ``PUT /<bucket>?versioning`` with a ``VersioningConfiguration``
            body; the body's MD5 is sent as ``Content-MD5``.

            :param Bucket: The bucket name.
            :param VersioningConfiguration: A dict carrying ``Status``, either
                ``"Enabled"`` or ``"Suspended"``.  ``MFADelete`` is not
                supported (it needs the MFA device's serial and token on the
                request).
            :param aspects: The aspects of the call.  Only
                ``ActionPattern.SINGLE_CALL`` is implemented.

            :returns: A response-metadata dict.

            :raises: :class:`SemanticError` when the configuration carries
                another status, any other member, or the aspects ask for an
                action pattern other than ``SINGLE_CALL``;
                :class:`ClientError` when S3 refuses the request.
        """
        _require_single_call(aspects=aspects,
                             operation="put_bucket_versioning")

        config = VersioningConfiguration
        if isinstance(config, dict) is False:
            errmsg = ("put_bucket_versioning: VersioningConfiguration must "
                      "be a dict carrying 'Status', got {}.".format(
                          type(config).__name__))
            raise SemanticError(errmsg)

        unsupported = sorted(name for name in config if name != "Status")
        if len(unsupported) > 0:
            errmsg = ("put_bucket_versioning: unsupported "
                      "VersioningConfiguration members {}; only 'Status' "
                      "is supported.".format(unsupported))
            raise SemanticError(errmsg)

        status = config.get("Status", None)
        if status not in S3_VERSIONING_STATUSES:
            errmsg = ("put_bucket_versioning: Status must be one of {}, "
                      "got {!r}.".format(list(S3_VERSIONING_STATUSES),
                                         status))
            raise SemanticError(errmsg)

        body = ('<VersioningConfiguration xmlns="{}">'
                "<Status>{}</Status>"
                "</VersioningConfiguration>".format(S3_XML_NAMESPACE, status)
                ).encode("utf-8")

        response = self._call(method="PUT", path="/{}".format(Bucket),
                              params={"versioning": ""}, body=body,
                              headers={"content-type": "application/xml",
                                       "content-md5": _content_md5(body)})

        rtnval = {"ResponseMetadata": {
            "HTTPStatusCode": getattr(response, "status_code", 200)}}
        return rtnval

    def get_bucket_versioning(self, *, Bucket: str,
                              aspects: AspectsRest = DEFAULT_REST_ASPECTS
                              ) -> Dict[str, Any]:
        """
            Read a bucket's versioning state.

            :param Bucket: The bucket name.
            :param aspects: The aspects of the call.  Only
                ``ActionPattern.SINGLE_CALL`` is implemented.

            :returns: A dict carrying ``Status`` (``"Enabled"`` or
                ``"Suspended"``) and ``MFADelete`` when S3 reports them.  A
                bucket that was never versioned has neither key, as in
                boto3.

            :raises: :class:`ClientError` when S3 refuses the request or
                answers with a body that is not XML.
        """
        _require_single_call(aspects=aspects,
                             operation="get_bucket_versioning")

        path = "/{}".format(Bucket)
        response = self._call(method="GET", path=path,
                              params={"versioning": ""})

        rtnval: Dict[str, Any] = {}

        root = _parse_xml_body(response=response,
                               operation="GetBucketVersioning",
                               url="{}{}".format(self._endpoint, path))
        if root is not None:
            for child in root:
                name = strip_namespace(child.tag)
                if name in ("Status", "MFADelete"):
                    rtnval[name] = (child.text or "").strip()

        return rtnval

    def list_object_versions(self, *, Bucket: str,
                             Prefix: Optional[str] = None,
                             aspects: AspectsRest = DEFAULT_REST_ASPECTS
                             ) -> Dict[str, Any]:
        """
            List every object version and delete marker in a bucket.

            ``GET /<bucket>?versions``, following ``NextKeyMarker`` /
            ``NextVersionIdMarker`` until ``IsTruncated`` is false, so the
            answer is the whole listing rather than its first page (a version
            missing from the listing would survive an "empty the bucket"
            sweep).  Keys are requested URL-encoded and decoded here, as
            botocore does, so a key holding characters XML cannot carry still
            lists.  In a bucket that was never versioned every object is
            listed with ``VersionId`` ``"null"``, which
            :meth:`delete_objects` accepts.

            :param Bucket: The bucket name.
            :param Prefix: Optional key prefix limiting the listing.
            :param aspects: The aspects of the call.  Only
                ``ActionPattern.SINGLE_CALL`` is implemented; each page is
                one call.

            :returns: A dict carrying ``Versions`` and ``DeleteMarkers``, each
                a list of dicts with at least ``Key``, ``VersionId`` and
                ``IsLatest`` (versions also carry ``Size``, ``ETag``,
                ``LastModified`` and ``StorageClass`` when S3 reports them),
                plus ``Name``, ``Prefix`` and ``IsTruncated`` (always
                ``False``).

            :raises: :class:`ClientError` when S3 refuses a page, answers a
                body that is not XML, or answers a truncated page without a
                new marker.
        """
        _require_single_call(aspects=aspects,
                             operation="list_object_versions")

        path = "/{}".format(Bucket)
        url = "{}{}".format(self._endpoint, path)

        versions: List[Dict[str, Any]] = []
        markers: List[Dict[str, Any]] = []
        markers_seen: List[Tuple[str, str]] = []

        key_marker: Optional[str] = None
        version_marker: Optional[str] = None

        while True:
            params: Dict[str, Any] = {"versions": "", "encoding-type": "url"}
            if Prefix is not None:
                params["prefix"] = Prefix
            if key_marker is not None:
                params["key-marker"] = key_marker
            if version_marker is not None:
                params["version-id-marker"] = version_marker

            response = self._call(method="GET", path=path, params=params)

            root = _parse_xml_body(response=response,
                                   operation="ListObjectVersions", url=url)
            if root is None:
                # An empty success body is not a listing; reading it as
                # "no versions" would let a non-empty bucket pass as empty.
                _raise_unreadable(response=response,
                                  operation="ListObjectVersions", url=url,
                                  reason="empty body")
            if strip_namespace(root.tag) != "ListVersionsResult":
                _raise_unreadable(response=response,
                                  operation="ListObjectVersions", url=url,
                                  reason="unexpected root element <{}>".format(
                                      strip_namespace(root.tag)),
                                  root=root)

            page = _decode_versions_page(root=root)
            versions.extend(page["Versions"])
            markers.extend(page["DeleteMarkers"])

            if page["IsTruncated"] is not True:
                break

            next_key = page["NextKeyMarker"]
            next_version = page["NextVersionIdMarker"]
            pair = (next_key or "", next_version or "")
            if next_key is None or len(next_key) == 0 or pair in markers_seen:
                err_msg_lines = ["S3 answered a truncated object-version "
                                 "page that cannot be continued."]
                err_msg_lines.append("URL: {}".format(url))
                err_msg_lines.append("NEXT KEY MARKER: {!r}".format(next_key))
                err_msg_lines.append("NEXT VERSION ID MARKER: {!r}".format(
                    next_version))
                err_msg_lines.append("ENTRIES READ: {}".format(
                    len(versions) + len(markers)))
                err_msg = os.linesep.join(err_msg_lines)
                raise ClientError(err_msg, code="InvalidPagination",
                                  status=getattr(response, "status_code", 0),
                                  detail="truncated page without a new "
                                         "NextKeyMarker/NextVersionIdMarker",
                                  body=getattr(response, "text", ""))
            markers_seen.append(pair)

            key_marker = next_key
            version_marker = next_version

        rtnval = {
            "Name": Bucket,
            "Prefix": Prefix if Prefix is not None else "",
            "Versions": versions,
            "DeleteMarkers": markers,
            "IsTruncated": False,
        }
        return rtnval

    def delete_objects(self, *, Bucket: str, Delete: Dict[str, Any],
                       aspects: AspectsRest = DEFAULT_REST_ASPECTS
                       ) -> Dict[str, Any]:
        """
            Delete objects, or specific object versions, from a bucket.

            ``POST /<bucket>?delete`` with a ``Delete`` body, in batches of at
            most :data:`S3_DELETE_OBJECTS_MAX` keys (the S3 limit), each with
            the ``Content-MD5`` S3 requires for this call.  Every batch is
            sent; S3 then reports per key, and any key it could not delete
            is raised once all batches have been sent, never returned
            silently.

            Naming a ``VersionId`` removes that version permanently; naming
            only a ``Key`` in a versioned bucket merely adds a delete marker.
            To empty a versioned bucket, delete every entry of
            :meth:`list_object_versions` (versions AND delete markers) by key
            and version id.

            :param Bucket: The bucket name.
            :param Delete: A dict carrying ``Objects``, a list of dicts with
                ``Key`` and an optional ``VersionId``, and an optional
                ``Quiet``.  Unlike boto3, ``Quiet`` defaults to ``True`` here:
                S3 then reports only the failures, which is all a caller
                emptying a bucket needs.
            :param aspects: The aspects of the call.  Only
                ``ActionPattern.SINGLE_CALL`` is implemented; each batch is
                one call.

            :returns: A dict carrying ``Deleted`` (empty in quiet mode) and
                ``Errors`` (always empty, since errors raise).

            :raises: :class:`ClientError` with code ``DeleteObjectsError``
                when S3 reports keys it did not delete; the message lists
                every failed key, version id and S3 error code, and
                ``xcpt.response`` carries ``Errors`` and ``Deleted``.
                :class:`ClientError` when S3 refuses a batch outright (raised
                at once) or answers a body that is not XML.
                :class:`SemanticError` when ``Delete`` is malformed or the
                aspects ask for an action pattern other than ``SINGLE_CALL``.
        """
        _require_single_call(aspects=aspects, operation="delete_objects")

        if isinstance(Delete, dict) is False:
            errmsg = ("delete_objects: Delete must be a dict carrying "
                      "'Objects', got {}.".format(type(Delete).__name__))
            raise SemanticError(errmsg)

        objects = Delete.get("Objects", None)
        if isinstance(objects, (list, tuple)) is False:
            errmsg = ("delete_objects: Delete['Objects'] must be a list of "
                      "{'Key': ..., 'VersionId': ...} dicts.")
            raise SemanticError(errmsg)

        quiet = Delete.get("Quiet", True)
        if isinstance(quiet, bool) is False:
            errmsg = ("delete_objects: Delete['Quiet'] must be a bool, got "
                      "{!r}.".format(quiet))
            raise SemanticError(errmsg)

        entries: List[Tuple[str, Optional[str]]] = []
        for index, item in enumerate(objects):
            key = item.get("Key", None) if isinstance(item, dict) else None
            if isinstance(key, str) is False or len(key) == 0:
                errmsg = ("delete_objects: Delete['Objects'][{}] has no "
                          "'Key'.".format(index))
                raise SemanticError(errmsg)
            version_id = item.get("VersionId", None)
            if version_id is not None and isinstance(version_id, str) is False:
                errmsg = ("delete_objects: Delete['Objects'][{}]['VersionId'] "
                          "must be a str.".format(index))
                raise SemanticError(errmsg)
            entries.append((key, version_id))

        path = "/{}".format(Bucket)
        url = "{}{}".format(self._endpoint, path)

        deleted: List[Dict[str, Any]] = []
        errors: List[Dict[str, Any]] = []
        last_response: Any = None

        for start in range(0, len(entries), S3_DELETE_OBJECTS_MAX):
            batch = entries[start:start + S3_DELETE_OBJECTS_MAX]
            body = _render_delete(entries=batch, quiet=quiet).encode("utf-8")

            response = self._call(method="POST", path=path,
                                  params={"delete": ""}, body=body,
                                  headers={"content-type": "application/xml",
                                           "content-md5": _content_md5(body)})
            last_response = response

            root = _parse_xml_body(response=response,
                                   operation="DeleteObjects", url=url)
            if root is None:
                if quiet is True:
                    # Quiet mode lists only failures; S3 may answer an
                    # all-success batch with an empty result.
                    continue
                _raise_unreadable(response=response, operation="DeleteObjects",
                                  url=url, reason="empty body")

            if strip_namespace(root.tag) != "DeleteResult":
                # For example a whole-request <Error> delivered with a
                # success status: nothing in it confirms a deletion.
                _raise_unreadable(response=response, operation="DeleteObjects",
                                  url=url, reason="unexpected root element "
                                  "<{}>".format(strip_namespace(root.tag)),
                                  root=root)

            batch_deleted, batch_errors = _decode_delete_result(root=root)
            deleted.extend(batch_deleted)
            errors.extend(batch_errors)

        if len(errors) > 0:
            err_msg_lines = ["S3 did not delete {} of the {} requested "
                             "objects.".format(len(errors), len(entries))]
            err_msg_lines.append("URL: {}".format(url))
            err_msg_lines.append("FAILED KEYS:")
            for entry in errors:
                err_msg_lines.append("    {!r} version={!r} code={} "
                                     "message={}".format(
                                         entry.get("Key", ""),
                                         entry.get("VersionId", None),
                                         entry.get("Code", ""),
                                         entry.get("Message", "")))
            err_msg = os.linesep.join(err_msg_lines)

            xcpt = ClientError(
                err_msg, code="DeleteObjectsError",
                status=getattr(last_response, "status_code", 0),
                detail="{} keys were not deleted".format(len(errors)),
                body=getattr(last_response, "text", ""))
            xcpt.response["Errors"] = errors
            xcpt.response["Deleted"] = deleted
            raise xcpt

        rtnval = {"Deleted": deleted, "Errors": []}
        return rtnval


class Route53Client:
    """
        The Route53 client, speaking REST-XML.
    """

    def __init__(self, *, transport: AwsTransport,
                 endpoint: Optional[str] = None) -> None:
        """
            Construct a Route53Client.

            :param transport: The shared :class:`AwsTransport`.
            :param endpoint: Optional endpoint override.
        """
        self._transport = transport
        if endpoint is not None:
            self._endpoint = endpoint.rstrip("/")
        else:
            self._endpoint = endpoint_for(service="route53",
                                          region=transport.region)
        return

    @property
    def endpoint(self) -> str:
        """
            Return the endpoint this client addresses.

            :returns: The endpoint URL.
        """
        rtnval = self._endpoint
        return rtnval

    def list_hosted_zones(self, **kwargs: Any) -> Dict[str, Any]:
        """
            List the account's hosted zones.

            Route53 answers at most 100 zones per call and marks a partial
            answer with ``IsTruncated`` and ``NextMarker``; every page is
            fetched, because a zone missing from the listing reads as "no
            such zone" to the caller.

            :returns: A dict carrying ``HostedZones``, each with ``Id`` and
                ``Name``.
        """
        url = "{}/{}/hostedzone".format(self._endpoint, ROUTE53_API_VERSION)

        collected: List[Any] = []
        params: Dict[str, Any] = {}
        markers_seen: List[str] = []

        while True:
            response = self._transport.send(service="route53", method="GET",
                                            url=url, params=params)
            self._transport.raise_for_status(response=response,
                                             method="GET", url=url)

            decoded = decode_response(getattr(response, "text", ""))

            zones = decoded.get("HostedZones", [])
            if isinstance(zones, list) is False:
                # One zone decodes as a structure and none as an empty text
                # node; both are normalised to a list.
                zones = [zones] if isinstance(zones, dict) is True else []
            collected.extend(zones)

            if decoded.get("IsTruncated", False) is not True:
                break

            marker = str(decoded.get("NextMarker", "") or "")
            if len(marker) == 0 or marker in markers_seen:
                # A truncated page without a fresh marker cannot be continued,
                # and returning what was read so far would under-report the
                # account's zones.
                err_msg_lines = ["Route53 answered a truncated hosted-zone "
                                 "page that cannot be continued."]
                err_msg_lines.append("URL: {}".format(url))
                err_msg_lines.append("NEXT MARKER: {!r}".format(marker))
                err_msg_lines.append("ZONES READ: {}".format(len(collected)))
                err_msg = os.linesep.join(err_msg_lines)
                raise ClientError(err_msg, code="InvalidPagination",
                                  status=getattr(response, "status_code", 0),
                                  detail="truncated page without a new "
                                         "NextMarker",
                                  body=getattr(response, "text", ""))
            markers_seen.append(marker)
            params = {"marker": marker}

        rtnval = {"HostedZones": collected}
        return rtnval

    def change_resource_record_sets(self, *, HostedZoneId: str,
                                    ChangeBatch: Dict[str, Any]
                                    ) -> Dict[str, Any]:
        """
            Apply a batch of record changes.

            Route53 applies the batch atomically, which is what makes an
            upsert-plus-delete safe to express as one call.

            :param HostedZoneId: The zone id, with or without its
                ``/hostedzone/`` prefix.
            :param ChangeBatch: The change batch.

            :returns: The decoded change info.
        """
        zone_id = HostedZoneId.rsplit("/", 1)[-1]

        url = "{}/{}/hostedzone/{}/rrset".format(
            self._endpoint, ROUTE53_API_VERSION, zone_id)

        body = _render_change_batch(batch=ChangeBatch).encode("utf-8")

        response = self._transport.send(
            service="route53", method="POST", url=url, body=body,
            headers={"content-type": "application/xml"})
        self._transport.raise_for_status(response=response, method="POST",
                                         url=url)

        rtnval = decode_response(getattr(response, "text", ""))
        return rtnval


class JsonServiceClient:
    """
        A JSON 1.1 service client.

        The operation is named in an ``X-Amz-Target`` header rather than by
        path, and both directions are JSON.

        :cvar SERVICE: The service name, which scopes the signature.
        :cvar TARGET_PREFIX: The prefix qualifying the operation name.
    """

    SERVICE: str = ""
    TARGET_PREFIX: str = ""

    def __init__(self, *, transport: AwsTransport,
                 endpoint: Optional[str] = None) -> None:
        """
            Construct a JsonServiceClient.

            :param transport: The shared :class:`AwsTransport`.
            :param endpoint: Optional endpoint override.
        """
        self._transport = transport
        if endpoint is not None:
            self._endpoint = endpoint.rstrip("/")
        else:
            self._endpoint = endpoint_for(service=self.SERVICE,
                                          region=transport.region)
        return

    @property
    def endpoint(self) -> str:
        """
            Return the endpoint this client addresses.

            :returns: The endpoint URL.
        """
        rtnval = self._endpoint
        return rtnval

    def call(self, operation: str, **kwargs: Any) -> Dict[str, Any]:
        """
            Invoke one operation.

            :param operation: The operation name, e.g. ``GetParameter``.
            :param kwargs: The operation parameters.

            :returns: The decoded response, empty when the body is empty.

            :raises: :class:`ClientError` when a success response carries a
                body that is not JSON (an intercepting proxy's HTML page, a
                truncated body), which must not read as an empty answer.
        """
        payload: Dict[str, Any] = {}
        for name, value in kwargs.items():
            if value is not None:
                payload[name] = value

        body = json.dumps(payload).encode("utf-8")

        headers = {
            "content-type": "application/x-amz-json-1.1",
            "x-amz-target": "{}.{}".format(self.TARGET_PREFIX, operation),
        }

        response = self._transport.send(service=self.SERVICE, method="POST",
                                        url=self._endpoint, body=body,
                                        headers=headers)
        self._transport.raise_for_status(response=response, method="POST",
                                         url=self._endpoint)

        text = getattr(response, "text", "")
        if text is None or len(text.strip()) == 0:
            rtnval: Dict[str, Any] = {}
            return rtnval

        try:
            decoded = response.json()
        except ValueError as xcpt:
            status = getattr(response, "status_code", 0)
            excerpt = text.strip()[:200]

            err_msg_lines = ["The AWS service answered with a body that is "
                             "not JSON."]
            err_msg_lines.append("OPERATION: {}".format(operation))
            err_msg_lines.append("URL: {}".format(self._endpoint))
            err_msg_lines.append("STATUS: {}".format(status))
            err_msg_lines.append("BODY: {}".format(excerpt))
            err_msg = os.linesep.join(err_msg_lines)

            raise ClientError(err_msg, code="NonJsonResponseBody",
                              status=status, detail=excerpt,
                              body=text) from xcpt

        if isinstance(decoded, dict) is False:
            rtnval = {"Value": decoded}
            return rtnval

        rtnval = decoded
        return rtnval

    def __getattr__(self, name: str) -> Any:
        """
            Expose every operation as a snake_case method.

            :param name: The snake_case operation name.

            :returns: A callable invoking that operation.
        """
        if name.startswith("_") is True:
            raise AttributeError(name)

        operation = "".join(part.title() for part in name.split("_"))

        def _invoke(**kwargs: Any) -> Dict[str, Any]:
            return self.call(operation, **kwargs)

        return _invoke


class SsmClient(JsonServiceClient):
    """
        The SSM Parameter Store client.
    """

    SERVICE = "ssm"
    TARGET_PREFIX = SSM_TARGET_PREFIX


class FsxClient(JsonServiceClient):
    """
        The FSx client.
    """

    SERVICE = "fsx"
    TARGET_PREFIX = FSX_TARGET_PREFIX


def _escape(value: str) -> str:
    """
        Escape text for inclusion in an XML body.

        :param value: The text.

        :returns: The escaped text.
    """
    rtnval = (value.replace("&", "&amp;").replace("<", "&lt;")
              .replace(">", "&gt;"))
    return rtnval


def _require_single_call(*, aspects: Any, operation: str) -> None:
    """
        Refuse an action pattern the S3 operations do not implement.

        The S3 operations make exactly one attempt per request; quietly
        ignoring a caller's ``DO_UNTIL_SUCCESS`` would take the persistence
        decision away from it, so any other pattern is refused.

        :param aspects: The caller's aspects.
        :param operation: The operation name, for the message.

        :returns: ``None``

        :raises: :class:`SemanticError` for any pattern but ``SINGLE_CALL``.
    """
    pattern = getattr(aspects, "action_pattern", ActionPattern.SINGLE_CALL)
    if pattern != ActionPattern.SINGLE_CALL:
        errmsg = ("{}: only ActionPattern.SINGLE_CALL is implemented by the "
                  "S3 client, got {!r}.".format(operation, pattern))
        raise SemanticError(errmsg)
    return


def _content_md5(body: bytes) -> str:
    """
        Compute the ``Content-MD5`` header value of a request body.

        MD5 is what S3 requires here as an integrity check, not a security
        primitive; ``usedforsecurity=False`` keeps it available on FIPS
        builds.

        :param body: The request body.

        :returns: The base64 encoded MD5 digest.
    """
    digest = hashlib.md5(body, usedforsecurity=False).digest()
    rtnval = base64.b64encode(digest).decode("ascii")
    return rtnval


def _parse_xml_body(*, response: Any, operation: str,
                    url: str) -> Optional[ElementTree.Element]:
    """
        Parse a success response's XML body.

        :param response: The response.
        :param operation: The operation name, for the message.
        :param url: The URL, for the message.

        :returns: The root element, or None when the body is empty.

        :raises: :class:`ClientError` with code ``NonXmlResponseBody`` when a
            non-empty body is not XML (an intercepting proxy's HTML page, a
            truncated body), which must not read as an empty answer.
    """
    text = getattr(response, "text", "")
    if text is None or len(text.strip()) == 0:
        rtnval: Optional[ElementTree.Element] = None
        return rtnval

    try:
        rtnval = ElementTree.fromstring(text)
    except ElementTree.ParseError as xcpt:
        status = getattr(response, "status_code", 0)
        excerpt = text.strip()[:200]

        err_msg_lines = ["S3 answered with a body that is not XML."]
        err_msg_lines.append("OPERATION: {}".format(operation))
        err_msg_lines.append("URL: {}".format(url))
        err_msg_lines.append("STATUS: {}".format(status))
        err_msg_lines.append("BODY: {}".format(excerpt))
        err_msg = os.linesep.join(err_msg_lines)

        raise ClientError(err_msg, code="NonXmlResponseBody", status=status,
                          detail=excerpt, body=text) from xcpt

    return rtnval


def _raise_unreadable(*, response: Any, operation: str, url: str,
                      reason: str,
                      root: Optional[ElementTree.Element] = None
                      ) -> NoReturn:
    """
        Raise for a success response whose body cannot be the answer.

        An ``<Error>`` document keeps its own code, so callers can key on it
        as they would on a failed status.

        :param response: The response.
        :param operation: The operation name, for the message.
        :param url: The URL, for the message.
        :param reason: What is wrong with the body.
        :param root: The parsed body, when there is one.

        :returns: Never returns.

        :raises: :class:`ClientError`.
    """
    status = getattr(response, "status_code", 0)
    text = getattr(response, "text", "") or ""

    code = "UnexpectedResponseBody"
    detail = reason
    if root is not None and strip_namespace(root.tag) == "Error":
        for child in root:
            name = strip_namespace(child.tag)
            if name == "Code" and len((child.text or "").strip()) > 0:
                code = (child.text or "").strip()
            elif name == "Message":
                detail = (child.text or "").strip()

    err_msg_lines = ["S3 answered a success status with a body that is not "
                     "a {} result ({}).".format(operation, reason)]
    err_msg_lines.append("URL: {}".format(url))
    err_msg_lines.append("STATUS: {}".format(status))
    err_msg_lines.append("CODE: {}".format(code))
    err_msg_lines.append("MESSAGE: {}".format(detail))
    err_msg = os.linesep.join(err_msg_lines)

    raise ClientError(err_msg, code=code, status=status, detail=detail,
                      body=text)


def _decode_versions_page(*, root: ElementTree.Element) -> Dict[str, Any]:
    """
        Decode one ``ListVersionsResult`` page.

        :param root: The page's root element.

        :returns: A dict carrying ``Versions``, ``DeleteMarkers``,
            ``IsTruncated``, ``NextKeyMarker`` and ``NextVersionIdMarker``
            (None when absent), with URL-encoded keys decoded.
    """
    versions: List[Dict[str, Any]] = []
    markers: List[Dict[str, Any]] = []
    top: Dict[str, str] = {}

    for element in root:
        name = strip_namespace(element.tag)
        if name in ("Version", "DeleteMarker"):
            entry: Dict[str, Any] = {}
            for child in element:
                if len(child) > 0:
                    # Owner and other nested structures are not needed.
                    continue
                entry[strip_namespace(child.tag)] = (child.text or "").strip()
            if "IsLatest" in entry:
                entry["IsLatest"] = entry["IsLatest"].lower() == "true"
            if "Size" in entry and entry["Size"].isdigit() is True:
                entry["Size"] = int(entry["Size"])
            if name == "Version":
                versions.append(entry)
            else:
                markers.append(entry)
        elif len(element) == 0:
            top[name] = (element.text or "").strip()

    encoded = top.get("EncodingType", "") == "url"

    def _decoded(value: Optional[str]) -> Optional[str]:
        if value is None or encoded is False:
            return value
        return urllib.parse.unquote_plus(value)

    for entry in versions + markers:
        if "Key" in entry:
            entry["Key"] = _decoded(entry["Key"])

    rtnval = {
        "Versions": versions,
        "DeleteMarkers": markers,
        "IsTruncated": top.get("IsTruncated", "false").lower() == "true",
        "NextKeyMarker": _decoded(top.get("NextKeyMarker", None)),
        "NextVersionIdMarker": top.get("NextVersionIdMarker", None),
    }
    return rtnval


def _render_delete(*, entries: List[Tuple[str, Optional[str]]],
                   quiet: bool) -> str:
    """
        Render a DeleteObjects request body.

        :param entries: The ``(key, version_id)`` pairs, version id None for
            the current version.
        :param quiet: Whether S3 should report only failures.

        :returns: The XML body.
    """
    parts: List[str] = []
    if quiet is True:
        parts.append("<Quiet>true</Quiet>")

    for key, version_id in entries:
        rendered = "<Key>{}</Key>".format(_escape(key))
        if version_id is not None:
            rendered += "<VersionId>{}</VersionId>".format(_escape(version_id))
        parts.append("<Object>{}</Object>".format(rendered))

    rtnval = '<Delete xmlns="{}">{}</Delete>'.format(S3_XML_NAMESPACE,
                                                     "".join(parts))
    return rtnval


def _decode_delete_result(*, root: ElementTree.Element) -> Any:
    """
        Decode a ``DeleteResult``.

        :param root: The result's root element.

        :returns: A ``(deleted, errors)`` pair of lists of dicts; deleted
            entries carry ``Key`` and, when present, ``VersionId``,
            ``DeleteMarker`` and ``DeleteMarkerVersionId``; errors carry
            ``Key``, ``VersionId``, ``Code`` and ``Message``.
    """
    deleted: List[Dict[str, Any]] = []
    errors: List[Dict[str, Any]] = []

    for element in root:
        name = strip_namespace(element.tag)
        if name not in ("Deleted", "Error"):
            continue
        entry: Dict[str, Any] = {}
        for child in element:
            entry[strip_namespace(child.tag)] = (child.text or "").strip()
        if "DeleteMarker" in entry:
            entry["DeleteMarker"] = entry["DeleteMarker"].lower() == "true"
        if name == "Deleted":
            deleted.append(entry)
        else:
            errors.append(entry)

    rtnval = (deleted, errors)
    return rtnval


def _render_change_batch(*, batch: Dict[str, Any]) -> str:
    """
        Render a Route53 change batch as XML.

        :param batch: The change batch.

        :returns: The XML body.
    """
    parts: List[str] = []

    comment = batch.get("Comment", None)
    if comment is not None:
        parts.append("<Comment>{}</Comment>".format(_escape(str(comment))))

    changes: List[str] = []
    for change in batch.get("Changes", []) or []:
        record = change.get("ResourceRecordSet", {}) or {}

        values = "".join(
            "<ResourceRecord><Value>{}</Value></ResourceRecord>".format(
                _escape(str(entry.get("Value", ""))))
            for entry in record.get("ResourceRecords", []) or [])

        record_parts = [
            "<Name>{}</Name>".format(_escape(str(record.get("Name", "")))),
            "<Type>{}</Type>".format(_escape(str(record.get("Type", "")))),
        ]
        ttl = record.get("TTL", None)
        if ttl is not None:
            record_parts.append("<TTL>{}</TTL>".format(ttl))
        record_parts.append(
            "<ResourceRecords>{}</ResourceRecords>".format(values))

        changes.append(
            "<Change><Action>{}</Action>"
            "<ResourceRecordSet>{}</ResourceRecordSet></Change>".format(
                _escape(str(change.get("Action", ""))),
                "".join(record_parts)))

    parts.append("<Changes>{}</Changes>".format("".join(changes)))

    rtnval = (
        '<ChangeResourceRecordSetsRequest '
        'xmlns="https://route53.amazonaws.com/doc/2013-04-01/">'
        "<ChangeBatch>{}</ChangeBatch>"
        "</ChangeResourceRecordSetsRequest>".format("".join(parts))
    )
    return rtnval


def build_clients(*, transport: AwsTransport) -> Dict[str, Any]:
    """
        Build every service client over one transport.

        :param transport: The shared :class:`AwsTransport`.

        :returns: A dict keyed by boto3 service name.
    """
    rtnval = {
        "ec2": Ec2Client(transport=transport),
        "s3": S3Client(transport=transport),
        "route53": Route53Client(transport=transport),
        "ssm": SsmClient(transport=transport),
        "fsx": FsxClient(transport=transport),
    }
    return rtnval
