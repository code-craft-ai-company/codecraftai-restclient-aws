"""
    .. module:: querycodec
    :platform: Darwin, Linux, Unix, Windows
    :synopsis: The EC2 Query-protocol codec — request flattening and response
               shape mapping.

    EC2 does not speak JSON.  Requests are form-encoded with a flattened
    parameter naming (``Filter.1.Name``, ``Filter.1.Value.1``), and responses
    are XML whose element names differ from the names callers read:

    .. code:: xml

        <DescribeVpcsResponse>
          <vpcSet>
            <item>
              <vpcId>vpc-123</vpcId>
              <cidrBlock>10.0.0.0/16</cidrBlock>
              <tagSet><item><key>Name</key><value>a</value></item></tagSet>
            </item>
          </vpcSet>
        </DescribeVpcsResponse>

    Callers read ``response["Vpcs"][0]["VpcId"]`` and
    ``["Tags"][0]["Key"]``.  That mapping is the risky part of this whole
    client: a collection mapped to the wrong name yields an EMPTY LIST, which
    reads as "no resources found" — so a create runs twice, or a teardown
    walks past live infrastructure and reports success.

    The mapping is mostly mechanical.  A ``<xxxSet>`` element is a list whose
    children are ``<item>``; its modelled name is the de-``Set``-ed,
    pluralised, UpperCamelCase form.  Everything else is UpperCamelCase.  The
    irregular cases are named explicitly in :data:`NAME_OVERRIDES` rather than
    left to the rule, because a wrong guess here is silent.

    The mechanical rule cannot be right everywhere, in either direction: the
    name a member has on the wire depends on the shape it belongs to.  An
    instance's ``<instanceState>`` is read as ``State`` and a volume's
    ``<status>`` as ``State``; ``Filters`` is sent as ``Filter.N`` and a
    network interface's ``Groups`` as ``SecurityGroupId.N``.  For those,
    :func:`rename_request_members` and :func:`decode_shaped_response` take
    per-shape name tables (:mod:`ccai.restclient.aws.ec2names`, generated
    from the EC2 service model) and fall back to the mechanical rule only for
    what the tables do not cover.

    .. moduleauthor:: Myron Walker <myron.walker@gmail.com>
"""

__author__ = "Myron Walker"
__copyright__ = "Copyright 2026, Code Craft AI LLC"
__credits__ = []


import xml.etree.ElementTree as ElementTree

from typing import Any, Dict, Optional, Tuple


# A per-shape member table: structure shape name -> {key: (name, shape of the
# value)}.  On the request side the key is the member name and the name is
# the wire name; on the response side the key is the wire name and the name
# is the member name.
MemberTables = Dict[str, Dict[str, Tuple[str, Optional[str]]]]

# A list table: list shape name -> shape of its items.
ListTables = Dict[str, Optional[str]]


# Elements whose modelled name the mechanical rule gets wrong.  Keyed by the
# wire name, lowercase.
NAME_OVERRIDES = {
    "instancesset": "Instances",
    "reservationset": "Reservations",
    "groupset": "Groups",
    "ipranges": "IpRanges",
    "ippermissions": "IpPermissions",
    "ippermissionsegress": "IpPermissionsEgress",
    "keyset": "KeyPairs",
    "iteminstancesset": "Instances",
    "networkinterfaceset": "NetworkInterfaces",
    "blockdevicemapping": "BlockDeviceMappings",
    "placementgroupset": "PlacementGroups",
    "volumeset": "Volumes",
    "attachmentset": "Attachments",
    "associationset": "Associations",
    "routeset": "Routes",
    "imagesset": "Images",
    "tagset": "Tags",
    "securitygroupinfo": "SecurityGroups",
    "internetgatewayset": "InternetGateways",
    "routetableset": "RouteTables",
    "subnetset": "Subnets",
    "vpcset": "Vpcs",
}

# List members whose wire name does not end in ``Set`` and is not in
# NAME_OVERRIDES.  An EMPTY one has no ``<item>`` children to detect it by, so
# the name has to say it is a list.  Keyed by the wire name, lowercase; the
# modelled name still follows the mechanical rule.
LIST_MEMBERS = (
    "groups",
    "ipv6ranges",
    "prefixlistids",
    "productcodes",
)

# Collections whose entries carry free text (tag keys and values): nothing
# inside them is coerced, so a tag whose value is "true" stays the string
# "true".  Keyed by the wire name, lowercase.
FREE_TEXT_COLLECTIONS = (
    "tagset",
)

# Values EC2 renders as XML text but callers read as booleans.
BOOLEAN_TEXT = {"true": True, "false": False}


def strip_namespace(tag: str) -> str:
    """
        Remove any XML namespace from an element tag.

        :param tag: The element tag.

        :returns: The local name.
    """
    if tag.startswith("{") is True:
        rtnval = tag.split("}", 1)[1]
        return rtnval

    rtnval = tag
    return rtnval


def _pluralize(name: str) -> str:
    """
        Pluralise an already-lowercased singular name.

        :param name: The singular name.

        :returns: The plural form.
    """
    if name.endswith("s") is True:
        rtnval = name
        return rtnval
    if name.endswith("y") is True and len(name) > 1:
        rtnval = name[:-1] + "ies"
        return rtnval

    rtnval = name + "s"
    return rtnval


def _upper_camel(name: str) -> str:
    """
        Convert a lowerCamelCase wire name to UpperCamelCase.

        :param name: The wire name.

        :returns: The modelled name.
    """
    if len(name) == 0:
        rtnval = name
        return rtnval

    rtnval = name[0].upper() + name[1:]
    return rtnval


def modeled_name(wire_name: str) -> str:
    """
        Map a wire element name to the name callers read.

        :param wire_name: The XML element's local name.

        :returns: The modelled name.
    """
    override = NAME_OVERRIDES.get(wire_name.lower(), None)
    if override is not None:
        rtnval = override
        return rtnval

    if wire_name.endswith("Set") is True:
        stem = wire_name[:-3]
        rtnval = _upper_camel(_pluralize_preserving(stem))
        return rtnval

    rtnval = _upper_camel(wire_name)
    return rtnval


def _pluralize_preserving(name: str) -> str:
    """
        Pluralise a camelCase stem without disturbing its casing.

        :param name: The stem.

        :returns: The pluralised stem.
    """
    if name.endswith("s") is True:
        rtnval = name
        return rtnval
    if name.endswith("y") is True and len(name) > 1:
        rtnval = name[:-1] + "ies"
        return rtnval

    rtnval = name + "s"
    return rtnval


def _is_list_container(element: Any) -> bool:
    """
        Report whether an element is a list wrapper.

        The two XML protocols spell repetition differently:

        * **Query** (EC2) wraps repeated structures in a container whose
          children are all ``<item>``;
        * **REST-XML** (S3, Route53) repeats a NAMED element inside a
          plural-named container — ``<HostedZones><HostedZone>...``.

        Both are detected structurally, so a collection this code has never
        seen still decodes as a list rather than collapsing into a single
        object — the failure that would otherwise read as "one resource" or
        "none".

        The named form additionally requires the container to be the plural of
        the child.  Without that, a single-field structure like
        ``<placement><availabilityZone>..</availabilityZone></placement>``
        would be mistaken for a one-element list, since it too has children
        that all share a tag.

        :param element: The element to inspect.

        :returns: True when the element is a list container.
    """
    children = list(element)
    if len(children) == 0:
        rtnval = False
        return rtnval

    tags = {strip_namespace(child.tag) for child in children}
    if len(tags) != 1:
        rtnval = False
        return rtnval

    child_tag = tags.pop()

    if child_tag == "item":
        rtnval = True
        return rtnval

    container = strip_namespace(element.tag)
    rtnval = container == _pluralize_preserving(child_tag)
    return rtnval


def _coerce_text(text: Optional[str]) -> Any:
    """
        Convert element text to the type callers expect.

        :param text: The element's text.

        :returns: A bool for true/false, otherwise the stripped string.
    """
    if text is None:
        rtnval: Any = ""
        return rtnval

    stripped = text.strip()

    lowered = stripped.lower()
    if lowered in BOOLEAN_TEXT:
        rtnval = BOOLEAN_TEXT[lowered]
        return rtnval

    rtnval = stripped
    return rtnval


def is_collection_tag(wire_name: str) -> bool:
    """
        Report whether an element name denotes a collection.

        Used for EMPTY elements, where there are no ``<item>`` children to
        detect structurally.  An empty ``<vpcSet/>`` must decode to ``[]``,
        not ``""``: the string iterates to nothing and so passes a loop
        silently, but breaks the moment a caller indexes, appends or type
        checks it — and it is the wrong answer regardless.

        :param wire_name: The element's local name.

        :returns: True when the element is a collection.
    """
    if wire_name.endswith("Set") is True:
        rtnval = True
        return rtnval

    override = NAME_OVERRIDES.get(wire_name.lower(), None)
    if override is not None:
        # Every override in the table names a collection.
        rtnval = True
        return rtnval

    if wire_name.lower() in LIST_MEMBERS:
        rtnval = True
        return rtnval

    rtnval = False
    return rtnval


def decode_element(element: Any, *, coerce_booleans: bool = True) -> Any:
    """
        Decode one XML element into modelled data.

        :param element: The element.
        :param coerce_booleans: Whether ``true``/``false`` leaf text becomes
            a bool.  Turned off below a free-text collection such as a tag
            set, whose values are strings whatever they spell.

        :returns: A dict, a list, or a scalar.
    """
    children = list(element)

    if len(children) == 0:
        text = element.text
        if text is None or len(text.strip()) == 0:
            if is_collection_tag(strip_namespace(element.tag)) is True:
                rtnval: Any = []
                return rtnval
        if coerce_booleans is False:
            rtnval = "" if text is None else text.strip()
            return rtnval
        rtnval = _coerce_text(text)
        return rtnval

    child_coerce = coerce_booleans
    if strip_namespace(element.tag).lower() in FREE_TEXT_COLLECTIONS:
        child_coerce = False

    if _is_list_container(element) is True:
        rtnval = [decode_element(child, coerce_booleans=child_coerce)
                  for child in children]
        return rtnval

    decoded: Dict[str, Any] = {}
    for child in children:
        name = modeled_name(strip_namespace(child.tag))
        value = decode_element(child, coerce_booleans=child_coerce)

        if name in decoded:
            # A repeated element without a Set wrapper still has to become a
            # list, or every occurrence but the last would be dropped.
            existing = decoded[name]
            if isinstance(existing, list) is True:
                existing.append(value)
            else:
                decoded[name] = [existing, value]
            continue

        decoded[name] = value

    rtnval = decoded
    return rtnval


def decode_response(xml_text: str) -> Dict[str, Any]:
    """
        Decode an EC2 Query-protocol response body.

        :param xml_text: The XML body.

        :returns: The modelled response dict, empty when the body is empty.
    """
    if xml_text is None or len(xml_text.strip()) == 0:
        rtnval: Dict[str, Any] = {}
        return rtnval

    root = ElementTree.fromstring(xml_text)

    decoded = decode_element(root)
    if isinstance(decoded, dict) is False:
        rtnval = {"Value": decoded}
        return rtnval

    rtnval = decoded
    return rtnval


def decode_shaped_element(element: Any, shape: Optional[str], *,
                          members: MemberTables, lists: ListTables,
                          coerce_booleans: bool = True) -> Any:
    """
        Decode one XML element whose shape the service model names.

        The member names come from the shape's table, keyed by the wire name,
        so the same wire name decodes differently under different parents.
        A child element the table does not list is not dropped: it is decoded
        by the mechanical rule of :func:`decode_element`.

        :param element: The element.
        :param shape: The element's shape name, or None for a scalar.
        :param members: The response member tables.
        :param lists: The response list tables.
        :param coerce_booleans: Whether ``true``/``false`` leaf text becomes
            a bool; see :func:`decode_element`.

        :returns: A dict for a structure, a list for a list, or a scalar.
    """
    children = list(element)

    child_coerce = coerce_booleans
    if strip_namespace(element.tag).lower() in FREE_TEXT_COLLECTIONS:
        child_coerce = False

    if shape is not None and shape in lists:
        # Every child of a modelled list is an entry, so an empty one is []
        # without its name having to say so.
        item_shape = lists[shape]
        rtnval: Any = [
            decode_shaped_element(child, item_shape, members=members,
                                  lists=lists, coerce_booleans=child_coerce)
            for child in children]
        return rtnval

    table = None
    if shape is not None:
        table = members.get(shape, None)

    if table is None:
        if shape is not None or len(children) > 0:
            # The tables do not know this shape, or the model calls the
            # element a scalar while the wire carries structure: decode what
            # is there by the mechanical rule.
            rtnval = decode_element(element, coerce_booleans=coerce_booleans)
            return rtnval
        # A modelled scalar.  Its name plays no part: an empty one is "",
        # whatever the name looks like.
        if coerce_booleans is False:
            rtnval = "" if element.text is None else element.text.strip()
            return rtnval
        rtnval = _coerce_text(element.text)
        return rtnval

    decoded: Dict[str, Any] = {}
    for child in children:
        wire_name = strip_namespace(child.tag)

        entry = table.get(wire_name, None)
        if entry is None:
            name = modeled_name(wire_name)
            value = decode_element(child, coerce_booleans=child_coerce)
        else:
            name, child_shape = entry
            value = decode_shaped_element(child, child_shape,
                                          members=members, lists=lists,
                                          coerce_booleans=child_coerce)

        if name in decoded:
            # A repeated element still has to become a list, or every
            # occurrence but the last would be dropped.
            existing = decoded[name]
            if isinstance(existing, list) is True:
                existing.append(value)
            else:
                decoded[name] = [existing, value]
            continue

        decoded[name] = value

    rtnval = decoded
    return rtnval


def decode_shaped_response(xml_text: str, shape: str, *,
                           members: MemberTables,
                           lists: ListTables) -> Dict[str, Any]:
    """
        Decode an EC2 Query-protocol response body by its modelled shape.

        :param xml_text: The XML body.
        :param shape: The name of the operation's response shape.
        :param members: The response member tables.
        :param lists: The response list tables.

        :returns: The modelled response dict, empty when the body is empty.
    """
    if xml_text is None or len(xml_text.strip()) == 0:
        rtnval: Dict[str, Any] = {}
        return rtnval

    root = ElementTree.fromstring(xml_text)

    decoded = decode_shaped_element(root, shape, members=members, lists=lists)
    if isinstance(decoded, dict) is False:
        rtnval = {"Value": decoded}
        return rtnval

    rtnval = decoded
    return rtnval


def rename_request_members(value: Any, shape: Optional[str], *,
                           members: MemberTables,
                           lists: ListTables) -> Any:
    """
        Rename the members of a request structure to their wire names.

        The result is meant for :func:`flatten_params`, which then only has
        to join the names: ``{"Filters": [{"Name": n, "Values": [v]}]}``
        becomes ``{"Filter": [{"Name": n, "Value": [v]}]}`` and so flattens
        to ``Filter.1.Name`` / ``Filter.1.Value.1``.

        A member the shape's table does not list keeps the name the caller
        gave it, and the caller's structure is not modified.

        :param value: The request value, in botocore spelling.
        :param shape: The value's shape name, or None when nothing at or
            below it is renamed.
        :param members: The request member tables.
        :param lists: The request list tables.

        :returns: The value with its members renamed.
    """
    if shape is None:
        rtnval = value
        return rtnval

    if isinstance(value, dict) is True:
        table = members.get(shape, None)
        if table is None:
            rtnval = value
            return rtnval

        renamed: Dict[str, Any] = {}
        for name, item in value.items():
            entry = table.get(name, None)
            if entry is None:
                renamed[name] = item
                continue

            wire_name, item_shape = entry
            renamed[wire_name] = rename_request_members(
                item, item_shape, members=members, lists=lists)

        rtnval = renamed
        return rtnval

    if isinstance(value, (list, tuple)) is True:
        if shape not in lists:
            rtnval = value
            return rtnval

        item_shape = lists[shape]
        rtnval = [rename_request_members(item, item_shape, members=members,
                                         lists=lists)
                  for item in value]
        return rtnval

    rtnval = value
    return rtnval


def flatten_params(value: Any, prefix: str = "",
                   into: Optional[Dict[str, str]] = None
                   ) -> Dict[str, str]:
    """
        Flatten a request structure into Query-protocol parameters.

        Lists are ONE-indexed — ``Filter.1.Name``, not ``Filter.0.Name`` —
        which is the detail most easily got wrong, and which EC2 answers with
        a confusing "missing parameter" rather than an index error.

        :param value: The value to flatten.
        :param prefix: The parameter-name prefix.
        :param into: The accumulator.

        :returns: The flat parameter mapping.
    """
    collected: Dict[str, str] = into if into is not None else {}

    if isinstance(value, dict) is True:
        for name, item in value.items():
            if item is None:
                continue
            child_prefix = name if len(prefix) == 0 else "{}.{}".format(
                prefix, name)
            flatten_params(item, child_prefix, collected)
        rtnval = collected
        return rtnval

    if isinstance(value, (list, tuple)) is True:
        for index, item in enumerate(value, start=1):
            child_prefix = "{}.{}".format(prefix, index)
            flatten_params(item, child_prefix, collected)
        rtnval = collected
        return rtnval

    if isinstance(value, bool) is True:
        collected[prefix] = "true" if value is True else "false"
        rtnval = collected
        return rtnval

    collected[prefix] = str(value)
    rtnval = collected
    return rtnval
