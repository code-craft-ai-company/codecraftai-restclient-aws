"""
    .. module:: test_serviceclients
    :platform: Darwin, Linux, Unix, Windows
    :synopsis: Tests for the AWS service clients.

    .. moduleauthor:: Myron Walker <myron.walker@gmail.com>
"""

__author__ = "Myron Walker"
__copyright__ = "Copyright 2026, Code Craft AI LLC"
__credits__ = []


import base64
import hashlib
import json
import os
import urllib.parse

from typing import Any, Dict, List, Optional

import requests

from ccai import testbase

from ccai.errors.exceptions import SemanticError, SkipError
from ccai.restclient.base.aspectsrest import ActionPattern, AspectsRest

from ccai.restclient.aws.awserror import ClientError
from ccai.restclient.aws.awstransport import (
    AwsTransport, endpoint_for, signing_region_for
)
from ccai.restclient.aws.serviceclients import build_clients
from ccai.restclient.base.awssigv4 import canonical_query_string


REGION = "us-east-2"


class FakeResponse:
    """
        Minimal stand-in for a ``requests.Response``.
    """

    def __init__(self, *, status_code: int = 200, text: str = "",
                 payload: Optional[Any] = None,
                 reason: str = "OK") -> None:
        self.status_code = status_code
        self.reason = reason
        self._payload = payload
        if payload is not None:
            self.text = json.dumps(payload)
        else:
            self.text = text

    def json(self) -> Any:
        if self._payload is not None:
            return self._payload
        return json.loads(self.text)


class FakeSession:
    """
        Records requests and replays queued responses.
    """

    def __init__(self) -> None:
        self.calls: List[Dict[str, Any]] = []
        self.responses: List[FakeResponse] = []
        self.default_response = FakeResponse(text="")

    def queue(self, response: FakeResponse) -> None:
        self.responses.append(response)
        return

    def request(self, method: str, url: str, params=None, data=None,
                headers=None, timeout=None) -> FakeResponse:
        self.calls.append({"method": method, "url": url,
                           "params": params or {}, "body": data,
                           "headers": headers or {}})

        if len(self.responses) > 0:
            rtnval = self.responses.pop(0)
            return rtnval

        rtnval = self.default_response
        return rtnval


def _clients(session=None):
    if session is None:
        session = FakeSession()
    transport = AwsTransport(access_key="AKIDEXAMPLE",
                             secret_key="secret", region=REGION,
                             session=session)
    return build_clients(transport=transport), session


# ----------------------------------------------------------------------
# endpoints and signing scope
# ----------------------------------------------------------------------

def test_regional_endpoints():
    assert endpoint_for(service="ec2", region="us-east-2") == \
        "https://ec2.us-east-2.amazonaws.com"
    assert endpoint_for(service="s3", region="us-east-2") == \
        "https://s3.us-east-2.amazonaws.com"
    return


def test_route53_is_global():
    # A regional route53 hostname does not resolve.
    assert endpoint_for(service="route53", region="us-east-2") == \
        "https://route53.amazonaws.com"
    assert signing_region_for(service="route53",
                              region="us-east-2") == "us-east-1"
    return


def test_every_request_is_sigv4_signed():
    clients, session = _clients()
    session.queue(FakeResponse(text="<DescribeVpcsResponse><vpcSet/>"
                                    "</DescribeVpcsResponse>"))

    clients["ec2"].describe_vpcs()

    authorization = session.calls[0]["headers"]["Authorization"]
    assert authorization.startswith("AWS4-HMAC-SHA256 ")
    assert "/us-east-2/ec2/aws4_request" in authorization
    return


def test_signature_is_scoped_per_service():
    clients, session = _clients()
    session.queue(FakeResponse(text=""))
    session.queue(FakeResponse(text=""))

    clients["s3"].head_bucket(Bucket="bkt-a")
    clients["ssm"].get_parameter(Name="/p")

    assert "/s3/aws4_request" in session.calls[0]["headers"]["Authorization"]
    assert "/ssm/aws4_request" in session.calls[1]["headers"]["Authorization"]
    return


# ----------------------------------------------------------------------
# EC2
# ----------------------------------------------------------------------

def test_ec2_action_is_derived_from_the_method_name():
    clients, session = _clients()
    session.queue(FakeResponse(text="<DescribeVpcsResponse><vpcSet/>"
                                    "</DescribeVpcsResponse>"))

    clients["ec2"].describe_vpcs()

    body = urllib.parse.parse_qs(session.calls[0]["body"].decode("utf-8"))
    assert body["Action"] == ["DescribeVpcs"]
    assert body["Version"] == ["2016-11-15"]
    return


def test_ec2_filters_are_flattened_one_indexed():
    clients, session = _clients()
    session.queue(FakeResponse(text="<DescribeVpcsResponse><vpcSet/>"
                                    "</DescribeVpcsResponse>"))

    clients["ec2"].describe_vpcs(
        Filters=[{"Name": "tag:owner", "Values": ["ccai"]}])

    # The wire names, not the botocore keyword names: EC2 defines Filter.N
    # and Value.M, and knows no parameter called Filters (MYT-171, D36).
    body = urllib.parse.parse_qs(session.calls[0]["body"].decode("utf-8"))
    assert body["Filter.1.Name"] == ["tag:owner"]
    assert body["Filter.1.Value.1"] == ["ccai"]
    return


def test_ec2_decodes_into_the_modeled_shape():
    clients, session = _clients()
    session.queue(FakeResponse(text=(
        "<DescribeVpcsResponse><vpcSet><item>"
        "<vpcId>vpc-1</vpcId><cidrBlock>10.0.0.0/16</cidrBlock>"
        "</item></vpcSet></DescribeVpcsResponse>")))

    result = clients["ec2"].describe_vpcs()

    assert result["Vpcs"][0]["VpcId"] == "vpc-1"
    return


def test_ec2_errors_carry_the_botocore_response_shape():
    clients, session = _clients()
    session.queue(FakeResponse(
        status_code=400, reason="Bad Request",
        text=("<Response><Errors><Error>"
              "<Code>InvalidVpcID.NotFound</Code>"
              "<Message>no such vpc</Message>"
              "</Error></Errors></Response>")))

    with testbase.raises(ClientError) as caught:
        clients["ec2"].describe_vpcs()

    # Consumer code reads xcpt.response["Error"]["Code"].
    assert caught.value.response["Error"]["Code"] == "InvalidVpcID.NotFound"
    assert caught.value.response["ResponseMetadata"]["HTTPStatusCode"] == 400
    return


# ----------------------------------------------------------------------
# EC2 request names are the wire names (MYT-171)
# ----------------------------------------------------------------------

def _ec2_request_body(session) -> Dict[str, List[str]]:
    rtnval = urllib.parse.parse_qs(session.calls[0]["body"].decode("utf-8"))
    return rtnval


def test_myt171_filters_and_ids_use_wire_names():
    clients, session = _clients()
    session.queue(FakeResponse(text="<DescribeVpcsResponse><vpcSet/>"
                                    "</DescribeVpcsResponse>"))

    clients["ec2"].describe_vpcs(
        Filters=[{"Name": "tag:Name", "Values": ["a", "b"]}],
        VpcIds=["vpc-1"])

    body = _ec2_request_body(session)
    assert body.get("Filter.1.Name") == ["tag:Name"]
    assert body.get("Filter.1.Value.1") == ["a"]
    assert body.get("Filter.1.Value.2") == ["b"]
    assert body.get("VpcId.1") == ["vpc-1"]
    assert "Filters.1.Name" not in body
    assert "VpcIds.1" not in body
    return


def test_myt171_tag_specifications_use_wire_names():
    clients, session = _clients()
    session.queue(FakeResponse(text=(
        "<CreateVpcResponse><vpc><vpcId>vpc-1</vpcId></vpc>"
        "</CreateVpcResponse>")))

    result = clients["ec2"].create_vpc(
        CidrBlock="10.0.0.0/16",
        TagSpecifications=[{"ResourceType": "vpc",
                            "Tags": [{"Key": "Name", "Value": "a"}]}])

    body = _ec2_request_body(session)
    assert body.get("CidrBlock") == ["10.0.0.0/16"]
    assert body.get("TagSpecification.1.ResourceType") == ["vpc"]
    assert body.get("TagSpecification.1.Tag.1.Key") == ["Name"]
    assert body.get("TagSpecification.1.Tag.1.Value") == ["a"]
    assert "TagSpecifications.1.ResourceType" not in body
    assert result["Vpc"]["VpcId"] == "vpc-1"
    return


def test_myt171_run_instances_names_depend_on_the_parent_shape():
    clients, session = _clients()
    session.queue(FakeResponse(text=(
        "<RunInstancesResponse><instancesSet><item>"
        "<instanceId>i-1</instanceId></item></instancesSet>"
        "</RunInstancesResponse>")))

    caller_kwargs = {
        "ImageId": "ami-1",
        "MinCount": 1,
        "MaxCount": 1,
        "SecurityGroupIds": ["sg-1", "sg-2"],
        "BlockDeviceMappings": [{"DeviceName": "/dev/sda1",
                                 "Ebs": {"VolumeSize": 80}}],
        "NetworkInterfaces": [{"DeviceIndex": 0, "SubnetId": "subnet-1",
                               "Groups": ["sg-3"]}],
    }

    result = clients["ec2"].run_instances(**caller_kwargs)

    body = _ec2_request_body(session)
    assert body.get("ImageId") == ["ami-1"]
    assert body.get("MinCount") == ["1"]
    assert body.get("SecurityGroupId.1") == ["sg-1"]
    assert body.get("SecurityGroupId.2") == ["sg-2"]
    assert body.get("BlockDeviceMapping.1.DeviceName") == ["/dev/sda1"]
    assert body.get("BlockDeviceMapping.1.Ebs.VolumeSize") == ["80"]
    assert body.get("NetworkInterface.1.DeviceIndex") == ["0"]
    assert body.get("NetworkInterface.1.SubnetId") == ["subnet-1"]
    # The same member name has a different wire name under another parent:
    # an interface's Groups are sent as SecurityGroupId.
    assert body.get("NetworkInterface.1.SecurityGroupId.1") == ["sg-3"]
    assert "NetworkInterfaces.1.Groups.1" not in body
    # The caller's structure is renamed in a copy, not in place.
    assert "Groups" in caller_kwargs["NetworkInterfaces"][0]
    assert result["Instances"][0]["InstanceId"] == "i-1"
    return


def test_myt171_scalar_members_can_be_renamed_too():
    clients, session = _clients()
    session.queue(FakeResponse(text=(
        "<CreateSecurityGroupResponse><groupId>sg-1</groupId>"
        "</CreateSecurityGroupResponse>")))

    result = clients["ec2"].create_security_group(
        GroupName="web", Description="web servers", VpcId="vpc-1")

    body = _ec2_request_body(session)
    assert body.get("GroupName") == ["web"]
    assert body.get("GroupDescription") == ["web servers"]
    assert "Description" not in body
    assert result["GroupId"] == "sg-1"
    return


def test_ec2_action_without_a_name_table_is_sent_as_spelled():
    clients, session = _clients()
    session.queue(FakeResponse(text=(
        "<FrobnicateWidgetsResponse><widgetSet><item>"
        "<widgetId>w-1</widgetId></item></widgetSet>"
        "</FrobnicateWidgetsResponse>")))

    result = clients["ec2"].frobnicate_widgets(WidgetIds=["w-1"])

    # An action the generated tables do not list is still callable; its
    # names follow the caller's spelling and the mechanical decoding rule.
    body = _ec2_request_body(session)
    assert body["Action"] == ["FrobnicateWidgets"]
    assert body["WidgetIds.1"] == ["w-1"]
    assert result["Widgets"][0]["WidgetId"] == "w-1"
    return


# ----------------------------------------------------------------------
# EC2 response names are the botocore member names (MYT-093)
# ----------------------------------------------------------------------

EC2_NS = 'xmlns="http://ec2.amazonaws.com/doc/2016-11-15/"'


DESCRIBE_INSTANCES = """<?xml version="1.0" encoding="UTF-8"?>
<DescribeInstancesResponse {ns}>
  <requestId>req-1</requestId>
  <reservationSet><item><reservationId>r-1</reservationId>
    <groupSet/>
    <instancesSet><item>
      <instanceId>i-111</instanceId>
      <instanceState><code>16</code><name>running</name></instanceState>
      <privateIpAddress>10.0.0.5</privateIpAddress>
      <ipAddress>1.2.3.4</ipAddress>
      <dnsName>ec2-1-2-3-4.compute-1.amazonaws.com</dnsName>
      <ebsOptimized>false</ebsOptimized>
      <placement><availabilityZone>us-east-1a</availabilityZone></placement>
      <groupSet><item><groupId>sg-1</groupId><groupName>a</groupName></item></groupSet>
      <productCodes/>
      <tagSet><item><key>managed</key><value>true</value></item>
              <item><key>Name</key><value>False</value></item></tagSet>
    </item></instancesSet>
  </item></reservationSet>
</DescribeInstancesResponse>""".format(ns=EC2_NS)


DESCRIBE_VOLUMES = """<?xml version="1.0" encoding="UTF-8"?>
<DescribeVolumesResponse {ns}>
  <volumeSet><item>
    <volumeId>vol-1</volumeId><size>80</size><status>in-use</status>
    <attachmentSet><item><volumeId>vol-1</volumeId><instanceId>i-111</instanceId>
      <status>attached</status></item></attachmentSet>
  </item></volumeSet>
</DescribeVolumesResponse>""".format(ns=EC2_NS)


DESCRIBE_SECURITY_GROUPS = """<?xml version="1.0" encoding="UTF-8"?>
<DescribeSecurityGroupsResponse {ns}>
  <securityGroupInfo><item>
    <groupId>sg-1</groupId><groupDescription>web</groupDescription>
    <ipPermissions><item>
      <ipProtocol>tcp</ipProtocol><fromPort>22</fromPort><toPort>22</toPort>
      <groups/>
      <ipRanges><item><cidrIp>0.0.0.0/0</cidrIp></item></ipRanges>
      <ipv6Ranges/>
      <prefixListIds/>
    </item></ipPermissions>
  </item></securityGroupInfo>
</DescribeSecurityGroupsResponse>""".format(ns=EC2_NS)


def test_myt093_instance_members_use_botocore_names():
    clients, session = _clients()
    session.queue(FakeResponse(text=DESCRIBE_INSTANCES))

    decoded = clients["ec2"].describe_instances()

    instance = decoded["Reservations"][0]["Instances"][0]
    assert instance.get("State", {}).get("Name") == "running"
    assert instance.get("PublicIpAddress") == "1.2.3.4"
    assert instance.get("PublicDnsName") == \
        "ec2-1-2-3-4.compute-1.amazonaws.com"
    assert instance.get("SecurityGroups", [{}])[0].get("GroupId") == "sg-1"
    # The wire names' own spellings are gone, not kept alongside.
    assert "InstanceState" not in instance
    assert "IpAddress" not in instance
    assert "DnsName" not in instance
    assert "Groups" not in instance
    # A reservation's <groupSet> is still 'Groups': the name depends on the
    # parent shape, which a table keyed by the wire name alone cannot say.
    assert decoded["Reservations"][0]["Groups"] == []
    return


def test_myt093_members_the_rule_already_named_are_unchanged():
    clients, session = _clients()
    session.queue(FakeResponse(text=DESCRIBE_INSTANCES))

    decoded = clients["ec2"].describe_instances()

    instance = decoded["Reservations"][0]["Instances"][0]
    assert instance["InstanceId"] == "i-111"
    assert instance["PrivateIpAddress"] == "10.0.0.5"
    assert instance["Placement"] == {"AvailabilityZone": "us-east-1a"}
    assert instance["EbsOptimized"] is False
    assert instance["ProductCodes"] == []
    # Tag values stay strings on this path too (MYT-435).
    values = {tag["Key"]: tag["Value"] for tag in instance["Tags"]}
    assert values == {"managed": "true", "Name": "False"}
    # An element the response shape does not model is kept, under its
    # mechanical name.
    assert decoded["RequestId"] == "req-1"
    return


def test_myt093_volume_and_attachment_status_is_state():
    clients, session = _clients()
    session.queue(FakeResponse(text=DESCRIBE_VOLUMES))

    decoded = clients["ec2"].describe_volumes()

    volume = decoded["Volumes"][0]
    assert volume.get("State") == "in-use"
    assert volume["Attachments"][0].get("State") == "attached"
    assert "Status" not in volume
    assert "Status" not in volume["Attachments"][0]
    assert volume["Size"] == "80"
    return


def test_myt093_security_group_description():
    clients, session = _clients()
    session.queue(FakeResponse(text=DESCRIBE_SECURITY_GROUPS))

    decoded = clients["ec2"].describe_security_groups()

    group = decoded["SecurityGroups"][0]
    assert group.get("Description") == "web"
    permission = group["IpPermissions"][0]
    # botocore names <groups> inside an IpPermission 'UserIdGroupPairs'.
    assert permission.get("UserIdGroupPairs") == []
    assert "Groups" not in permission
    assert permission["IpRanges"] == [{"CidrIp": "0.0.0.0/0"}]
    assert permission["Ipv6Ranges"] == []
    assert permission["PrefixListIds"] == []
    return


# ----------------------------------------------------------------------
# S3
# ----------------------------------------------------------------------

def test_head_bucket_404_is_reported_as_code_404():
    clients, session = _clients()
    session.queue(FakeResponse(status_code=404, reason="Not Found", text=""))

    with testbase.raises(ClientError) as caught:
        clients["s3"].head_bucket(Bucket="missing")

    # A failed HEAD has no body, so the status stands in as the code —
    # callers key on it to tell "absent" from "denied".
    assert caught.value.response["Error"]["Code"] == "404"
    return


def test_head_bucket_403_is_not_mistaken_for_absent():
    clients, session = _clients()
    session.queue(FakeResponse(status_code=403, reason="Forbidden", text=""))

    with testbase.raises(ClientError) as caught:
        clients["s3"].head_bucket(Bucket="denied")

    assert caught.value.response["Error"]["Code"] != "404"
    return


def test_create_bucket_omits_the_location_constraint_when_absent():
    clients, session = _clients()
    session.queue(FakeResponse(text=""))

    clients["s3"].create_bucket(Bucket="bkt-a")

    # us-east-1 rejects a request that carries a LocationConstraint.
    assert session.calls[0]["body"] is None
    return


def test_create_bucket_sends_the_location_constraint_when_given():
    clients, session = _clients()
    session.queue(FakeResponse(text=""))

    clients["s3"].create_bucket(
        Bucket="bkt-a",
        CreateBucketConfiguration={"LocationConstraint": "us-east-2"})

    body = session.calls[0]["body"].decode("utf-8")
    assert "<LocationConstraint>us-east-2</LocationConstraint>" in body
    return


def test_list_buckets_reads_names_not_owner_display_name():
    clients, session = _clients()
    session.queue(FakeResponse(text=(
        '<ListAllMyBucketsResult>'
        "<Owner><DisplayName>owner-display</DisplayName></Owner>"
        "<Buckets><Bucket><Name>bkt-a</Name></Bucket>"
        "<Bucket><Name>bkt-b</Name></Bucket></Buckets>"
        "</ListAllMyBucketsResult>")))

    result = clients["s3"].list_buckets()

    names = [entry["Name"] for entry in result["Buckets"]]
    assert names == ["bkt-a", "bkt-b"]
    assert "owner-display" not in names
    return


def test_bucket_tagging_round_trip():
    clients, session = _clients()
    session.queue(FakeResponse(text=""))
    session.queue(FakeResponse(text=(
        "<Tagging><TagSet>"
        "<Tag><Key>owner</Key><Value>ccai</Value></Tag>"
        "</TagSet></Tagging>")))

    clients["s3"].put_bucket_tagging(
        Bucket="bkt-a",
        Tagging={"TagSet": [{"Key": "owner", "Value": "ccai"}]})
    read = clients["s3"].get_bucket_tagging(Bucket="bkt-a")

    written = session.calls[0]["body"].decode("utf-8")
    assert "<Key>owner</Key><Value>ccai</Value>" in written
    assert session.calls[0]["params"] == {"tagging": ""}
    assert read["TagSet"] == [{"Key": "owner", "Value": "ccai"}]
    return


def test_tag_values_are_xml_escaped():
    clients, session = _clients()
    session.queue(FakeResponse(text=""))

    clients["s3"].put_bucket_tagging(
        Bucket="bkt-a",
        Tagging={"TagSet": [{"Key": "k", "Value": "a & b <c>"}]})

    body = session.calls[0]["body"].decode("utf-8")
    assert "a &amp; b &lt;c&gt;" in body
    return


# ----------------------------------------------------------------------
# S3 versioning, version listing and batch delete (W10, MYT-402)
# ----------------------------------------------------------------------

def _md5_of(body: bytes) -> str:
    return base64.b64encode(hashlib.md5(body, usedforsecurity=False).digest()).decode("ascii")


def _signed_headers(call: Dict[str, Any]) -> List[str]:
    authorization = call["headers"]["Authorization"]
    signed = authorization.split("SignedHeaders=")[1].split(",")[0]
    return signed.split(";")


def test_w10_put_bucket_versioning_matches_the_provisioning_probe():
    # bucketmanager.enable_versioning calls exactly this.
    clients, session = _clients()
    session.queue(FakeResponse(text=""))

    result = clients["s3"].put_bucket_versioning(
        Bucket="bkt-a", VersioningConfiguration={"Status": "Enabled"})

    call = session.calls[0]
    assert call["method"] == "PUT"
    assert call["url"] == "https://s3.us-east-2.amazonaws.com/bkt-a"
    assert call["params"] == {"versioning": ""}
    body = call["body"]
    assert b"<Status>Enabled</Status>" in body
    assert b"<VersioningConfiguration" in body
    assert call["headers"]["content-md5"] == _md5_of(body)
    assert "content-md5" in _signed_headers(call)
    assert result["ResponseMetadata"]["HTTPStatusCode"] == 200
    return


def test_w10_put_bucket_versioning_suspended():
    clients, session = _clients()
    session.queue(FakeResponse(text=""))

    clients["s3"].put_bucket_versioning(
        Bucket="bkt-a", VersioningConfiguration={"Status": "Suspended"})

    assert b"<Status>Suspended</Status>" in session.calls[0]["body"]
    return


@testbase.parametrize("config", [
    {"Status": "Disabled"},
    {},
    {"Status": "Enabled", "MFADelete": "Enabled"},
    "Enabled",
])
def test_w10_put_bucket_versioning_rejects_bad_configuration(config):
    clients, session = _clients()

    with testbase.raises(SemanticError):
        clients["s3"].put_bucket_versioning(
            Bucket="bkt-a", VersioningConfiguration=config)

    assert session.calls == []
    return


def test_w10_get_bucket_versioning():
    clients, session = _clients()
    session.queue(FakeResponse(text=(
        '<VersioningConfiguration xmlns="http://s3.amazonaws.com/doc/'
        '2006-03-01/"><Status>Enabled</Status></VersioningConfiguration>')))
    session.queue(FakeResponse(text=(
        '<VersioningConfiguration xmlns="http://s3.amazonaws.com/doc/'
        '2006-03-01/"/>')))

    enabled = clients["s3"].get_bucket_versioning(Bucket="bkt-a")
    never = clients["s3"].get_bucket_versioning(Bucket="bkt-b")

    assert session.calls[0]["method"] == "GET"
    assert session.calls[0]["params"] == {"versioning": ""}
    assert enabled == {"Status": "Enabled"}
    # A never-versioned bucket has no Status, as in boto3.
    assert never == {}
    return


def _versions_page(*, versions: List[tuple], markers: List[tuple],
                   truncated: bool, next_key: Optional[str] = None,
                   next_version: Optional[str] = None) -> str:
    parts = ['<ListVersionsResult xmlns="http://s3.amazonaws.com/doc/'
             '2006-03-01/">', "<Name>bkt-a</Name>",
             "<EncodingType>url</EncodingType>",
             "<IsTruncated>{}</IsTruncated>".format(
                 "true" if truncated else "false")]
    if next_key is not None:
        parts.append("<NextKeyMarker>{}</NextKeyMarker>".format(next_key))
    if next_version is not None:
        parts.append("<NextVersionIdMarker>{}</NextVersionIdMarker>".format(
            next_version))
    for key, version_id, latest in versions:
        parts.append(
            "<Version><Key>{}</Key><VersionId>{}</VersionId>"
            "<IsLatest>{}</IsLatest><Size>12</Size>"
            "<Owner><ID>abc</ID></Owner></Version>".format(
                key, version_id, "true" if latest else "false"))
    for key, version_id, latest in markers:
        parts.append(
            "<DeleteMarker><Key>{}</Key><VersionId>{}</VersionId>"
            "<IsLatest>{}</IsLatest></DeleteMarker>".format(
                key, version_id, "true" if latest else "false"))
    parts.append("</ListVersionsResult>")
    return "".join(parts)


def test_w10_list_object_versions_follows_both_markers():
    clients, session = _clients()
    session.queue(FakeResponse(text=_versions_page(
        versions=[("a.txt", "v2", True), ("a.txt", "v1", False)],
        markers=[("b%20c.txt", "m1", True)],
        truncated=True, next_key="b%20c.txt", next_version="m1")))
    session.queue(FakeResponse(text=_versions_page(
        versions=[("d%2Be.txt", "null", True)], markers=[],
        truncated=False)))

    result = clients["s3"].list_object_versions(Bucket="bkt-a",
                                                Prefix="logs/")

    first, second = session.calls
    assert first["method"] == "GET"
    assert first["url"] == "https://s3.us-east-2.amazonaws.com/bkt-a"
    assert first["params"] == {"versions": "", "encoding-type": "url",
                               "prefix": "logs/"}
    # The next page starts after the last key AND version of the previous
    # one; the URL-encoded marker is decoded before it is sent back.
    assert second["params"] == {"versions": "", "encoding-type": "url",
                                "prefix": "logs/", "key-marker": "b c.txt",
                                "version-id-marker": "m1"}

    assert [(v["Key"], v["VersionId"]) for v in result["Versions"]] == [
        ("a.txt", "v2"), ("a.txt", "v1"), ("d+e.txt", "null")]
    assert [(m["Key"], m["VersionId"]) for m in result["DeleteMarkers"]] == [
        ("b c.txt", "m1")]
    assert result["Versions"][0]["IsLatest"] is True
    assert result["Versions"][1]["IsLatest"] is False
    assert result["Versions"][0]["Size"] == 12
    assert "Owner" not in result["Versions"][0]
    assert result["IsTruncated"] is False
    return


def test_w10_list_object_versions_without_prefix():
    clients, session = _clients()
    session.queue(FakeResponse(text=_versions_page(
        versions=[], markers=[], truncated=False)))

    result = clients["s3"].list_object_versions(Bucket="bkt-a")

    assert session.calls[0]["params"] == {"versions": "",
                                          "encoding-type": "url"}
    assert result["Versions"] == []
    assert result["DeleteMarkers"] == []
    return


def test_w10_list_object_versions_stuck_marker_raises():
    clients, session = _clients()
    page = _versions_page(versions=[("a", "v1", True)], markers=[],
                          truncated=True, next_key="a", next_version="v1")
    session.queue(FakeResponse(text=page))
    session.queue(FakeResponse(text=page))

    with testbase.raises(ClientError) as caught:
        clients["s3"].list_object_versions(Bucket="bkt-a")

    assert caught.value.code == "InvalidPagination"
    assert len(session.calls) == 2
    return


def test_w10_list_object_versions_truncated_without_marker_raises():
    clients, session = _clients()
    session.queue(FakeResponse(text=_versions_page(
        versions=[("a", "v1", True)], markers=[], truncated=True)))

    with testbase.raises(ClientError) as caught:
        clients["s3"].list_object_versions(Bucket="bkt-a")

    assert caught.value.code == "InvalidPagination"
    return


@testbase.parametrize("text,code", [
    ("<html><body>proxy login", "NonXmlResponseBody"),
    ("", "UnexpectedResponseBody"),
    ("<html><body>proxy</body></html>", "UnexpectedResponseBody"),
])
def test_w10_list_object_versions_unreadable_body_is_not_empty(text, code):
    # A body that is not a listing must never read as "no versions".
    clients, session = _clients()
    session.queue(FakeResponse(text=text))

    with testbase.raises(ClientError) as caught:
        clients["s3"].list_object_versions(Bucket="bkt-a")

    assert caught.value.code == code
    return


def test_w10_delete_objects_batches_of_1000_with_content_md5():
    clients, session = _clients()
    for _ in range(3):
        session.queue(FakeResponse(text=(
            '<DeleteResult xmlns="http://s3.amazonaws.com/doc/2006-03-01/"/>'
        )))

    objects = [{"Key": "k{}".format(index), "VersionId": "v{}".format(index)}
               for index in range(2500)]
    result = clients["s3"].delete_objects(Bucket="bkt-a",
                                          Delete={"Objects": objects})

    assert len(session.calls) == 3
    counts = []
    for call in session.calls:
        assert call["method"] == "POST"
        assert call["url"] == "https://s3.us-east-2.amazonaws.com/bkt-a"
        assert call["params"] == {"delete": ""}
        assert call["headers"]["content-md5"] == _md5_of(call["body"])
        assert "content-md5" in _signed_headers(call)
        text = call["body"].decode("utf-8")
        # Quiet defaults to True.
        assert "<Quiet>true</Quiet>" in text
        counts.append(text.count("<Object>"))
    assert counts == [1000, 1000, 500]
    assert ("<Object><Key>k1000</Key><VersionId>v1000</VersionId></Object>"
            in session.calls[1]["body"].decode("utf-8"))
    assert result == {"Deleted": [], "Errors": []}
    return


def test_w10_delete_objects_renders_keys_safely():
    clients, session = _clients()
    session.queue(FakeResponse(text="<DeleteResult/>"))

    clients["s3"].delete_objects(Bucket="bkt-a", Delete={
        "Objects": [{"Key": "a&b<c>.txt"}, {"Key": "plain", "VersionId": None}],
        "Quiet": True})

    text = session.calls[0]["body"].decode("utf-8")
    assert "<Object><Key>a&amp;b&lt;c&gt;.txt</Key></Object>" in text
    # No VersionId element for a current-version delete.
    assert "<Object><Key>plain</Key></Object>" in text
    return


def test_w10_delete_objects_verbose_returns_deleted():
    clients, session = _clients()
    session.queue(FakeResponse(text=(
        "<DeleteResult>"
        "<Deleted><Key>a</Key><VersionId>v1</VersionId></Deleted>"
        "<Deleted><Key>b</Key><DeleteMarker>true</DeleteMarker>"
        "<DeleteMarkerVersionId>m9</DeleteMarkerVersionId></Deleted>"
        "</DeleteResult>")))

    result = clients["s3"].delete_objects(Bucket="bkt-a", Delete={
        "Objects": [{"Key": "a", "VersionId": "v1"}, {"Key": "b"}],
        "Quiet": False})

    assert "<Quiet>" not in session.calls[0]["body"].decode("utf-8")
    assert result["Deleted"] == [
        {"Key": "a", "VersionId": "v1"},
        {"Key": "b", "DeleteMarker": True, "DeleteMarkerVersionId": "m9"}]
    assert result["Errors"] == []
    return


def test_w10_delete_objects_per_key_errors_raise_after_every_batch():
    clients, session = _clients()
    session.queue(FakeResponse(text=(
        "<DeleteResult><Error><Key>k3</Key><VersionId>v3</VersionId>"
        "<Code>AccessDenied</Code><Message>Access Denied</Message></Error>"
        "</DeleteResult>")))
    session.queue(FakeResponse(text=(
        "<DeleteResult><Error><Key>k1001</Key><VersionId>v1001</VersionId>"
        "<Code>InternalError</Code><Message>try again</Message></Error>"
        "</DeleteResult>")))

    objects = [{"Key": "k{}".format(index), "VersionId": "v{}".format(index)}
               for index in range(1200)]

    with testbase.raises(ClientError) as caught:
        clients["s3"].delete_objects(Bucket="bkt-a",
                                     Delete={"Objects": objects})

    # The second batch is still sent; the failures are raised together.
    assert len(session.calls) == 2
    xcpt = caught.value
    assert xcpt.code == "DeleteObjectsError"
    assert xcpt.response["Error"]["Code"] == "DeleteObjectsError"
    message = str(xcpt)
    assert "'k3'" in message and "AccessDenied" in message
    assert "'k1001'" in message and "InternalError" in message
    assert [entry["Key"] for entry in xcpt.response["Errors"]] == [
        "k3", "k1001"]
    return


def test_w10_delete_objects_error_document_with_200_raises():
    clients, session = _clients()
    session.queue(FakeResponse(text=(
        "<Error><Code>SlowDown</Code><Message>Reduce your request rate."
        "</Message></Error>")))

    with testbase.raises(ClientError) as caught:
        clients["s3"].delete_objects(Bucket="bkt-a",
                                     Delete={"Objects": [{"Key": "a"}]})

    assert caught.value.code == "SlowDown"
    return


def test_w10_delete_objects_non_xml_body_raises():
    clients, session = _clients()
    session.queue(FakeResponse(text="<html>proxy"))

    with testbase.raises(ClientError) as caught:
        clients["s3"].delete_objects(Bucket="bkt-a",
                                     Delete={"Objects": [{"Key": "a"}]})

    assert caught.value.code == "NonXmlResponseBody"
    return


def test_w10_delete_objects_nothing_to_delete_sends_nothing():
    clients, session = _clients()

    result = clients["s3"].delete_objects(Bucket="bkt-a",
                                          Delete={"Objects": []})

    assert session.calls == []
    assert result == {"Deleted": [], "Errors": []}
    return


@testbase.parametrize("delete", [
    None,
    {},
    {"Objects": "a"},
    {"Objects": [{"VersionId": "v1"}]},
    {"Objects": [{"Key": ""}]},
    {"Objects": [{"Key": "a", "VersionId": 7}]},
    {"Objects": [{"Key": "a"}], "Quiet": "yes"},
])
def test_w10_delete_objects_rejects_malformed_requests(delete):
    clients, session = _clients()

    with testbase.raises(SemanticError):
        clients["s3"].delete_objects(Bucket="bkt-a", Delete=delete)

    assert session.calls == []
    return


def test_w10_empty_a_versioned_bucket_end_to_end():
    # What provisioning's BucketManager.destroy needs: list every version
    # and delete marker, delete them by key and version id, then delete the
    # bucket.
    clients, session = _clients()
    session.queue(FakeResponse(text=_versions_page(
        versions=[("a", "v2", True), ("a", "v1", False)],
        markers=[("b", "m1", True)], truncated=False)))
    session.queue(FakeResponse(text="<DeleteResult/>"))
    session.queue(FakeResponse(status_code=204, text=""))

    s3 = clients["s3"]
    listing = s3.list_object_versions(Bucket="bkt-a")
    objects = [{"Key": entry["Key"], "VersionId": entry["VersionId"]}
               for entry in listing["Versions"] + listing["DeleteMarkers"]]
    s3.delete_objects(Bucket="bkt-a", Delete={"Objects": objects})
    s3.delete_bucket(Bucket="bkt-a")

    text = session.calls[1]["body"].decode("utf-8")
    for key, version_id in (("a", "v2"), ("a", "v1"), ("b", "m1")):
        assert ("<Object><Key>{}</Key><VersionId>{}</VersionId></Object>"
                .format(key, version_id)) in text
    assert session.calls[2]["method"] == "DELETE"
    return


@testbase.parametrize("operation,kwargs", [
    ("put_bucket_versioning",
     {"Bucket": "b", "VersioningConfiguration": {"Status": "Enabled"}}),
    ("get_bucket_versioning", {"Bucket": "b"}),
    ("list_object_versions", {"Bucket": "b"}),
    ("delete_objects", {"Bucket": "b", "Delete": {"Objects": [{"Key": "a"}]}}),
])
def test_w10_unsupported_action_pattern_is_refused(operation, kwargs):
    # The S3 calls make one attempt; a persistence pattern the caller asked
    # for is refused rather than silently ignored.
    clients, session = _clients()
    aspects = AspectsRest(action_pattern=ActionPattern.DO_UNTIL_SUCCESS)

    with testbase.raises(SemanticError):
        getattr(clients["s3"], operation)(aspects=aspects, **kwargs)

    assert session.calls == []
    return


def test_w10_explicit_single_call_aspects_are_accepted():
    clients, session = _clients()
    session.queue(FakeResponse(text=""))

    clients["s3"].put_bucket_versioning(
        Bucket="b", VersioningConfiguration={"Status": "Enabled"},
        aspects=AspectsRest(action_pattern=ActionPattern.SINGLE_CALL))

    assert len(session.calls) == 1
    return


def test_w10_live_versioned_bucket_round_trip():
    # Needs a real, disposable S3 bucket: every version in it is deleted.
    if os.environ.get("RUN_LIVE_AWS_S3", "0") != "1":
        raise SkipError("RUN_LIVE_AWS_S3 != 1; live S3 test skipped (needs "
                        "a disposable bucket in CCAI_LIVE_S3_BUCKET).")

    bucket = os.environ.get("CCAI_LIVE_S3_BUCKET", "")
    access_key = os.environ.get("AWS_ACCESS_KEY_ID", "")
    secret_key = os.environ.get("AWS_SECRET_ACCESS_KEY", "")
    region = os.environ.get("AWS_REGION", "us-east-1")
    if len(bucket) == 0 or len(access_key) == 0 or len(secret_key) == 0:
        raise SkipError("CCAI_LIVE_S3_BUCKET, AWS_ACCESS_KEY_ID and "
                        "AWS_SECRET_ACCESS_KEY must be set.")

    transport = AwsTransport(access_key=access_key, secret_key=secret_key,
                             region=region,
                             session_token=os.environ.get("AWS_SESSION_TOKEN"))
    s3 = build_clients(transport=transport)["s3"]

    s3.put_bucket_versioning(Bucket=bucket,
                             VersioningConfiguration={"Status": "Enabled"})
    assert s3.get_bucket_versioning(Bucket=bucket)["Status"] == "Enabled"

    listing = s3.list_object_versions(Bucket=bucket)
    objects = [{"Key": entry["Key"], "VersionId": entry["VersionId"]}
               for entry in listing["Versions"] + listing["DeleteMarkers"]]
    s3.delete_objects(Bucket=bucket, Delete={"Objects": objects})

    after = s3.list_object_versions(Bucket=bucket)
    assert after["Versions"] == [] and after["DeleteMarkers"] == []
    return


# ----------------------------------------------------------------------
# Route53
# ----------------------------------------------------------------------

def test_list_hosted_zones_shape():
    clients, session = _clients()
    session.queue(FakeResponse(text=(
        "<ListHostedZonesResponse><HostedZones>"
        "<HostedZone><Id>/hostedzone/Z1</Id>"
        "<Name>example.com.</Name></HostedZone>"
        "</HostedZones></ListHostedZonesResponse>")))

    result = clients["route53"].list_hosted_zones()

    zones = result["HostedZones"]
    assert zones[0]["Id"] == "/hostedzone/Z1"
    assert zones[0]["Name"] == "example.com."
    return


def test_change_batch_is_rendered_and_zone_id_is_stripped():
    clients, session = _clients()
    session.queue(FakeResponse(text=(
        "<ChangeResourceRecordSetsResponse><ChangeInfo>"
        "<Id>/change/C1</Id><Status>PENDING</Status>"
        "</ChangeInfo></ChangeResourceRecordSetsResponse>")))

    result = clients["route53"].change_resource_record_sets(
        HostedZoneId="/hostedzone/Z1",
        ChangeBatch={"Changes": [{
            "Action": "UPSERT",
            "ResourceRecordSet": {
                "Name": "srv-a.example.com.", "Type": "A", "TTL": 300,
                "ResourceRecords": [{"Value": "1.2.3.4"}]}}]})

    call = session.calls[0]
    # The zone id arrives prefixed and must not be doubled in the path.
    assert call["url"].endswith("/hostedzone/Z1/rrset")

    body = call["body"].decode("utf-8")
    assert "<Action>UPSERT</Action>" in body
    assert "<Name>srv-a.example.com.</Name>" in body
    assert "<TTL>300</TTL>" in body
    assert "<Value>1.2.3.4</Value>" in body
    assert result["ChangeInfo"]["Status"] == "PENDING"
    return


# ----------------------------------------------------------------------
# JSON 1.1 services
# ----------------------------------------------------------------------

def test_ssm_names_the_operation_in_the_target_header():
    clients, session = _clients()
    session.queue(FakeResponse(payload={"Parameter": {"Value": "ami-123"}}))

    result = clients["ssm"].get_parameter(Name="/aws/service/ami")

    headers = session.calls[0]["headers"]
    assert headers["x-amz-target"] == "AmazonSSM.GetParameter"
    assert headers["content-type"] == "application/x-amz-json-1.1"
    assert json.loads(session.calls[0]["body"]) == {"Name":
                                                    "/aws/service/ami"}
    assert result["Parameter"]["Value"] == "ami-123"
    return


def test_fsx_uses_its_own_target_prefix():
    clients, session = _clients()
    session.queue(FakeResponse(payload={"FileSystems": [
        {"DNSName": "fs-1.fsx.amazonaws.com",
         "LustreConfiguration": {"MountName": "abcd"}}]}))

    result = clients["fsx"].describe_file_systems(FileSystemIds=["fs-1"])

    headers = session.calls[0]["headers"]
    assert headers["x-amz-target"] == \
        "AWSSimbaAPIService_v20180301.DescribeFileSystems"
    entry = result["FileSystems"][0]
    assert entry["DNSName"] == "fs-1.fsx.amazonaws.com"
    assert entry["LustreConfiguration"]["MountName"] == "abcd"
    return


def test_json_errors_read_the_type_field():
    clients, session = _clients()
    session.queue(FakeResponse(
        status_code=400, reason="Bad Request",
        payload={"__type": "com.amazon.ssm#ParameterNotFound",
                 "message": "no such parameter"}))

    with testbase.raises(ClientError) as caught:
        clients["ssm"].get_parameter(Name="/missing")

    # JSON services qualify the type with a namespace that must be stripped.
    assert caught.value.response["Error"]["Code"] == "ParameterNotFound"
    return


def test_none_valued_json_parameters_are_dropped():
    clients, session = _clients()
    session.queue(FakeResponse(payload={}))

    clients["ssm"].get_parameter(Name="/p", WithDecryption=None)

    assert json.loads(session.calls[0]["body"]) == {"Name": "/p"}
    return


def _zones_page(ids: List[str], next_marker: Optional[str]) -> str:
    zones = "".join(
        "<HostedZone><Id>/hostedzone/{0}</Id><Name>{0}.example.</Name>"
        "</HostedZone>".format(zone_id) for zone_id in ids)
    truncated = "true" if next_marker is not None else "false"
    marker = "" if next_marker is None else \
        "<NextMarker>{}</NextMarker>".format(next_marker)
    rtnval = ('<ListHostedZonesResponse xmlns="https://route53.amazonaws.com/'
              'doc/2013-04-01/"><HostedZones>{}</HostedZones>'
              "<IsTruncated>{}</IsTruncated>{}<MaxItems>100</MaxItems>"
              "</ListHostedZonesResponse>".format(zones, truncated, marker))
    return rtnval


def test_myt869_list_hosted_zones_follows_next_marker():
    clients, session = _clients()
    session.queue(FakeResponse(text=_zones_page(["Z1", "Z2"], "Z3")))
    session.queue(FakeResponse(text=_zones_page(["Z3"], None)))

    result = clients["route53"].list_hosted_zones()

    ids = [zone["Id"] for zone in result["HostedZones"]]
    # Route53 answers at most 100 zones per call; a zone on a later page
    # must not read as absent.
    assert ids == ["/hostedzone/Z1", "/hostedzone/Z2", "/hostedzone/Z3"]
    assert session.calls[0]["params"] == {}
    assert session.calls[1]["params"] == {"marker": "Z3"}
    return


def test_myt869_truncated_page_without_a_new_marker_raises():
    clients, session = _clients()
    session.queue(FakeResponse(text=_zones_page(["Z1"], "Z2")))
    session.queue(FakeResponse(text=_zones_page(["Z2"], "Z2")))

    with testbase.raises(ClientError) as caught:
        clients["route53"].list_hosted_zones()

    assert caught.value.code == "InvalidPagination"
    assert len(session.calls) == 2
    return


def test_list_hosted_zones_with_no_zones_is_empty():
    clients, session = _clients()
    session.queue(FakeResponse(text=_zones_page([], None)))

    result = clients["route53"].list_hosted_zones()

    assert result["HostedZones"] == []
    return


# ----------------------------------------------------------------------
# non-JSON success bodies (MYT-782)
# ----------------------------------------------------------------------

def test_myt782_non_json_success_body_is_an_error():
    clients, session = _clients()
    session.queue(FakeResponse(
        text="<html><body>Proxy maintenance page</body></html>"))

    with testbase.raises(ClientError) as caught:
        clients["ssm"].get_parameter(Name="/p")

    # An intercepting proxy's 200 page must not read as an empty answer.
    assert caught.value.code == "NonJsonResponseBody"
    assert caught.value.status == 200
    assert "Proxy maintenance page" in caught.value.body
    return


def test_empty_json_success_body_is_still_an_empty_dict():
    clients, session = _clients()
    session.queue(FakeResponse(text=""))

    result = clients["ssm"].delete_parameter(Name="/p")

    assert result == {}
    return


# ----------------------------------------------------------------------
# the query that is signed is the query that is sent (MYT-774, D14)
# ----------------------------------------------------------------------

class PreparingSession(FakeSession):
    """
        Records the URL ``requests`` would put on the wire for each call.
        Prepares the request only; nothing is sent.
    """

    def __init__(self) -> None:
        super().__init__()
        self.prepared_urls: List[str] = []

    def request(self, method: str, url: str, params=None, data=None,
                headers=None, timeout=None) -> FakeResponse:
        prepared = requests.Request(method, url, params=params, data=data,
                                    headers=headers).prepare()
        self.prepared_urls.append(prepared.url)
        rtnval = super().request(method, url, params=params, data=data,
                                 headers=headers, timeout=timeout)
        return rtnval


def test_myt774_none_valued_param_is_sent_as_signed():
    session = PreparingSession()
    transport = AwsTransport(access_key="AKIDEXAMPLE", secret_key="secret",
                             region=REGION, session=session)

    transport.send(service="s3", method="GET",
                   url="https://s3.us-east-2.amazonaws.com/bkt-a",
                   params={"acl": None, "tagging": ""})

    # The signer canonicalises None as 'acl='; the wire must carry it too,
    # or the request no longer matches its signature.
    signed = canonical_query_string({"acl": None, "tagging": ""})
    sent = urllib.parse.urlsplit(session.prepared_urls[0]).query
    sent_canonical = "&".join(sorted(sent.split("&")))
    assert sent_canonical == signed, (sent, signed)
    assert session.calls[0]["params"] == {"acl": "", "tagging": ""}
    return
