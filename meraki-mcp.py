# Copyright 2026 Cisco Systems, Inc. and its affiliates
#
# SPDX-License-Identifier: MIT

import os
import sys
import json
import meraki
import asyncio
import functools
from datetime import datetime, timedelta, timezone
from typing import Dict, List, Optional, Any, TypedDict, Union, Callable
from pydantic import BaseModel, Field
from meraki_mcp_server import MerakiMCP
from meraki_mcp_config import (
    CLIENTS_MAX_PAGES,
    CLIENTS_PER_PAGE,
    CLIENTS_SDK_OPTIONS,
    clients_note,
    fetch_network_clients,
    HTTP_TRANSPORTS,
    get_auth_token,
    get_meraki_base_url,
    get_meraki_caller,
    get_read_only_mode,
    guard_write_operation,
    normalize_transport,
    serve_http,
    to_json,
)

# Transport configuration
MCP_TRANSPORT = os.getenv("MCP_TRANSPORT", "stdio").lower()
MCP_HOST = os.getenv("MCP_HOST", "127.0.0.1")
MCP_PORT = int(os.getenv("MCP_PORT", "8000"))

# Create an MCP server
mcp = MerakiMCP("Meraki Magic MCP", host=MCP_HOST, port=MCP_PORT)

# Configuration
MERAKI_API_KEY = os.getenv("MERAKI_API_KEY")
MERAKI_ORG_ID = os.getenv("MERAKI_ORG_ID")
MERAKI_BASE_URL = get_meraki_base_url()
MERAKI_CALLER = get_meraki_caller()
READ_ONLY_MODE = get_read_only_mode()

if not MERAKI_API_KEY:
    print(
        "FATAL: MERAKI_API_KEY is not set. Set it in the MCP client env block or the process environment.",
        file=sys.stderr,
    )
    sys.exit(1)

# Initialize Meraki API client using Meraki SDK
dashboard = meraki.DashboardAPI(
    api_key=MERAKI_API_KEY,
    base_url=MERAKI_BASE_URL,
    caller=MERAKI_CALLER,
    suppress_logging=True,
    maximum_retries=3,
    wait_on_rate_limit=True,
)

# Separate client for client lists, which need different paging and timeouts
clients_dashboard = meraki.DashboardAPI(
    api_key=MERAKI_API_KEY,
    base_url=MERAKI_BASE_URL,
    caller=MERAKI_CALLER,
    suppress_logging=True,
    wait_on_rate_limit=True,
    **CLIENTS_SDK_OPTIONS,
)

###################
# ASYNC UTILITIES
###################

def to_async(func: Callable) -> Callable:
    """
    Convert a synchronous function to an asynchronous function

    Args:
        func: The synchronous function to convert

    Returns:
        An asynchronous version of the function
    """
    @functools.wraps(func)
    async def wrapper(*args, **kwargs):
        return await asyncio.to_thread(func, *args, **kwargs)
    return wrapper

def threaded_tool(func: Callable) -> Callable:
    """
    Register a synchronous function as an MCP tool that runs in a worker thread.

    FastMCP calls synchronous tools directly on the event loop, so a slow Meraki
    request would stall every other client of the HTTP transports. The registered
    tool keeps the function's name, docstring and signature; the function itself
    is returned unchanged so it can still be called directly.
    """
    mcp.tool()(to_async(func))
    return func

def _build_kwargs(**params) -> dict:
    """Return only non-None keyword arguments. Correctly handles False and 0."""
    return {k: v for k, v in params.items() if v is not None}

def _parse_time(value: str) -> datetime:
    """Parse a Meraki timestamp; those without an offset are UTC."""
    parsed = datetime.fromisoformat(value)
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)

def _guard_write(method_name: str, confirm_destructive_action: bool = False, params: Optional[dict] = None) -> str | None:
    return guard_write_operation(method_name, READ_ONLY_MODE, confirm_destructive_action, params)

def _organization_id_for_device(serial: str, org_id: Optional[str] = None) -> str:
    """Return the given or configured organization ID, else look it up from the device's network."""
    if org_id or MERAKI_ORG_ID:
        return org_id or MERAKI_ORG_ID
    device = dashboard.devices.getDevice(serial)
    network_id = device.get("networkId")
    if not network_id:
        raise ValueError(
            f"Device {serial} is not assigned to a network; pass org_id or set MERAKI_ORG_ID"
        )
    return dashboard.networks.getNetwork(network_id)["organizationId"]

def _single_device_result(results: list, serial: str, not_found_message: str) -> str:
    """Return the entry for serial from an organization-wide list, or a not-found error."""
    for entry in results or []:
        if entry.get("serial") == serial:
            return to_json(entry)
    return to_json({"error": not_found_message, "serial": serial})

# Create async versions of commonly used Meraki API methods
async_get_organizations = to_async(dashboard.organizations.getOrganizations)
async_get_organization = to_async(dashboard.organizations.getOrganization)
async_get_organization_networks = to_async(dashboard.organizations.getOrganizationNetworks)
async_get_organization_devices = to_async(dashboard.organizations.getOrganizationDevices)
async_get_network = to_async(dashboard.networks.getNetwork)
async_get_network_devices = to_async(dashboard.networks.getNetworkDevices)
async_get_network_clients = to_async(dashboard.networks.getNetworkClients)
async_get_device = to_async(dashboard.devices.getDevice)
async_update_device = to_async(dashboard.devices.updateDevice)
async_get_wireless_ssids = to_async(dashboard.wireless.getNetworkWirelessSsids)
async_update_wireless_ssid = to_async(dashboard.wireless.updateNetworkWirelessSsid)

###################
# SCHEMA DEFINITIONS
###################

# Wireless SSID Schema
class Dot11wSettings(BaseModel):
    enabled: bool = Field(False, description="Whether 802.11w is enabled or not")
    required: bool = Field(False, description="Whether 802.11w is required or not")

class Dot11rSettings(BaseModel):
    enabled: bool = Field(False, description="Whether 802.11r is enabled or not")
    adaptive: bool = Field(False, description="Whether 802.11r is adaptive or not")

class RadiusServer(BaseModel):
    host: str = Field(..., description="IP address of the RADIUS server")
    port: int = Field(..., description="Port of the RADIUS server")
    secret: str = Field(..., description="Secret for the RADIUS server")
    radsecEnabled: Optional[bool] = Field(None, description="Whether RADSEC is enabled or not")
    openRoamingCertificateId: Optional[int] = Field(None, description="OpenRoaming certificate ID")
    caCertificate: Optional[str] = Field(None, description="CA certificate for RADSEC")

class SsidUpdateSchema(BaseModel):
    name: Optional[str] = Field(None, description="The name of the SSID")
    enabled: Optional[bool] = Field(None, description="Whether the SSID is enabled or not")
    authMode: Optional[str] = Field(None, description="The auth mode for the SSID (e.g., 'open', 'psk', '8021x-radius')")
    enterpriseAdminAccess: Optional[str] = Field(None, description="Enterprise admin access setting")
    encryptionMode: Optional[str] = Field(None, description="The encryption mode for the SSID")
    psk: Optional[str] = Field(None, description="The pre-shared key for the SSID when using PSK auth mode")
    wpaEncryptionMode: Optional[str] = Field(None, description="WPA encryption mode (e.g., 'WPA1 and WPA2', 'WPA2 only')")
    dot11w: Optional[Dot11wSettings] = Field(None, description="802.11w settings")
    dot11r: Optional[Dot11rSettings] = Field(None, description="802.11r settings")
    splashPage: Optional[str] = Field(None, description="The type of splash page for the SSID")
    radiusServers: Optional[List[RadiusServer]] = Field(None, description="List of RADIUS servers")
    visible: Optional[bool] = Field(None, description="Whether the SSID is visible or not")
    availableOnAllAps: Optional[bool] = Field(None, description="Whether the SSID is available on all APs")
    bandSelection: Optional[str] = Field(None, description="Band selection for SSID (e.g., '5 GHz band only', 'Dual band operation')")

# Firewall Rule Schema
class FirewallRule(BaseModel):
    comment: str = Field(..., description="Description of the firewall rule")
    policy: str = Field(..., description="'allow' or 'deny'")
    protocol: str = Field(..., description="The protocol (e.g., 'tcp', 'udp', 'any')")
    srcPort: Optional[str] = Field("Any", description="Source port (e.g., '80', '443-8080', 'Any')")
    srcCidr: str = Field("Any", description="Source CIDR (e.g., '192.168.1.0/24', 'Any')")
    destPort: Optional[str] = Field("Any", description="Destination port (e.g., '80', '443-8080', 'Any')")
    destCidr: str = Field("Any", description="Destination CIDR (e.g., '192.168.1.0/24', 'Any')")
    syslogEnabled: Optional[bool] = Field(False, description="Whether syslog is enabled for this rule")

# Device Update Schema
class DeviceUpdateSchema(BaseModel):
    name: Optional[str] = Field(None, description="The name of the device")
    tags: Optional[List[str]] = Field(None, description="List of tags for the device")
    lat: Optional[float] = Field(None, description="Latitude of the device")
    lng: Optional[float] = Field(None, description="Longitude of the device")
    address: Optional[str] = Field(None, description="Physical address of the device")
    notes: Optional[str] = Field(None, description="Notes for the device")
    moveMapMarker: Optional[bool] = Field(None, description="Whether to move the map marker or not")
    switchProfileId: Optional[str] = Field(None, description="Switch profile ID")
    floorPlanId: Optional[str] = Field(None, description="Floor plan ID")

# Network Update Schema
class NetworkUpdateSchema(BaseModel):
    name: Optional[str] = Field(None, description="The name of the network")
    timeZone: Optional[str] = Field(None, description="The timezone of the network")
    tags: Optional[List[str]] = Field(None, description="List of tags for the network")
    enrollmentString: Optional[str] = Field(None, description="Enrollment string for the network")
    notes: Optional[str] = Field(None, description="Notes for the network")

# Admin Creation Schema
class AdminCreationSchema(BaseModel):
    email: str = Field(..., description="Email address of the admin")
    name: str = Field(..., description="Name of the admin")
    orgAccess: str = Field(..., description="Access level for the organization")
    tags: Optional[List[str]] = Field(None, description="List of tags for the admin")
    networks: Optional[List[dict]] = Field(None, description="Network access for the admin")

# Action Batch Schema
class ActionBatchSchema(BaseModel):
    actions: List[dict] = Field(..., description="List of actions to perform")
    confirmed: bool = Field(True, description="Whether the batch is confirmed")
    synchronous: bool = Field(False, description="Whether the batch is synchronous")

# VPN Configuration Schema
class VpnSiteToSiteSchema(BaseModel):
    mode: str = Field(..., description="VPN mode (none, full, or hub-and-spoke)")
    hubs: Optional[List[dict]] = Field(None, description="List of hub configurations")
    subnets: Optional[List[dict]] = Field(None, description="List of subnet configurations")

# Content Filtering Schema
class ContentFilteringSchema(BaseModel):
    allowedUrlPatterns: Optional[List[str]] = Field(None, description="URL patterns to allow")
    blockedUrlPatterns: Optional[List[str]] = Field(None, description="URL patterns to block")
    blockedUrlCategories: Optional[List[str]] = Field(None, description="IDs of URL categories to block")
    urlCategoryListSize: Optional[str] = Field(None, description="'topSites' or 'fullList'")

# Traffic Shaping Schema
class TrafficShapingSchema(BaseModel):
    globalBandwidthLimits: Optional[dict] = Field(None, description="Global bandwidth limits")
    rules: Optional[List[dict]] = Field(None, description="Traffic shaping rules")

# Camera Sense Schema
class CameraSenseSchema(BaseModel):
    senseEnabled: Optional[bool] = Field(None, description="Whether camera sense is enabled")
    mqttBrokerId: Optional[str] = Field(None, description="MQTT broker ID")
    audioDetection: Optional[dict] = Field(None, description="Audio detection settings")

# Switch QoS Rule Schema
class SwitchQosRuleSchema(BaseModel):
    vlan: int = Field(..., description="VLAN ID")
    protocol: str = Field(..., description="Protocol (tcp, udp, any)")
    srcPort: int = Field(..., description="Source port")
    srcPortRange: Optional[str] = Field(None, description="Source port range")
    dstPort: Optional[int] = Field(None, description="Destination port")
    dstPortRange: Optional[str] = Field(None, description="Destination port range")
    dscp: Optional[int] = Field(None, description="DSCP value")

#######################
# ORGANIZATION TOOLS  #
#######################

# Get organizations
@mcp.tool()
async def get_organizations() -> str:
    """Get a list of organizations the user has access to"""
    organizations = await async_get_organizations()
    return to_json(organizations)

# Get organization details
@mcp.tool()
async def get_organization_details(org_id: Optional[str] = None) -> str:
    """Get details for a specific organization, defaults to the configured organization"""
    organization_id = org_id or MERAKI_ORG_ID
    org_details = await async_get_organization(organization_id)
    return to_json(org_details)

# Get networks from Meraki
@mcp.tool()
async def get_networks(org_id: Optional[str] = None) -> str:
    """Get a list of networks from Meraki"""
    organization_id = org_id or MERAKI_ORG_ID
    networks = await async_get_organization_networks(organization_id)
    return to_json(networks)

# Get devices from Meraki
@mcp.tool()
async def get_devices(org_id: Optional[str] = None) -> str:
    """Get a list of devices from Meraki (auto-paginates)"""
    organization_id = org_id or MERAKI_ORG_ID
    devices = await async_get_organization_devices(organization_id, total_pages='all', perPage=1000)
    return to_json(devices)

# Create network in Meraki
@threaded_tool
def create_network(name: str, tags: list[str], productTypes: list[str], org_id: Optional[str] = None, copyFromNetworkId: Optional[str] = None) -> str:
    """Create a new network in Meraki, optionally copying from another network."""
    blocked = _guard_write("createOrganizationNetwork")
    if blocked:
        return blocked
    organization_id = org_id or MERAKI_ORG_ID
    kwargs = {}
    if copyFromNetworkId:
        kwargs['copyFromNetworkId'] = copyFromNetworkId
    network = dashboard.organizations.createOrganizationNetwork(organization_id, name, productTypes, tags=tags, **kwargs)
    return to_json(network)

# Delete network in Meraki
@threaded_tool
def delete_network(network_id: str, confirm_destructive_action: bool = False) -> str:
    """Delete a network in Meraki."""
    blocked = _guard_write("deleteNetwork", confirm_destructive_action)
    if blocked:
        return blocked
    dashboard.networks.deleteNetwork(network_id)
    return f"Network {network_id} deleted"

# Get organization status
@threaded_tool
def get_organization_status(org_id: Optional[str] = None) -> str:
    """Get the status and health of an organization (device counts by status and product type)"""
    organization_id = org_id or MERAKI_ORG_ID
    status = dashboard.organizations.getOrganizationDevicesStatusesOverview(organization_id)
    return to_json(status)

# Get organization inventory
@threaded_tool
def get_organization_inventory(org_id: Optional[str] = None) -> str:
    """Get the inventory for an organization"""
    organization_id = org_id or MERAKI_ORG_ID
    inventory = dashboard.organizations.getOrganizationInventoryDevices(organization_id, total_pages='all', perPage=1000)
    return to_json(inventory)

# Get organization license state
@threaded_tool
def get_organization_license(org_id: Optional[str] = None) -> str:
    """Get the license state for an organization"""
    organization_id = org_id or MERAKI_ORG_ID
    license_state = dashboard.organizations.getOrganizationLicensesOverview(organization_id)
    return to_json(license_state)

# Get organization configuration changes
@threaded_tool
def get_organization_conf_change(org_id: Optional[str] = None) -> str:
    """Get the org change state for an organization"""
    organization_id = org_id or MERAKI_ORG_ID
    org_config_changes = dashboard.organizations.getOrganizationConfigurationChanges(organization_id, total_pages='all', perPage=1000)
    return to_json(org_config_changes)

#######################
# NETWORK TOOLS       #
#######################

# Get network details
@threaded_tool
def get_network_details(network_id: str) -> str:
    """Get details for a specific network"""
    network = dashboard.networks.getNetwork(network_id)
    return to_json(network)

# Get network devices
@threaded_tool
def get_network_devices(network_id: str) -> str:
    """Get a list of devices in a specific network"""
    devices = dashboard.networks.getNetworkDevices(network_id)
    return to_json(devices)

# Update network
@threaded_tool
def update_network(network_id: str, update_data: NetworkUpdateSchema) -> str:
    """
    Update a network's properties using a schema-validated model

    Args:
        network_id: The ID of the network to update
        update_data: Network properties to update (name, timeZone, tags, enrollmentString, notes)
    """
    blocked = _guard_write("updateNetwork")
    if blocked:
        return blocked

    # Convert the Pydantic model to a dictionary and filter out None values
    update_dict = update_data.model_dump(exclude_none=True)

    result = dashboard.networks.updateNetwork(network_id, **update_dict)
    return to_json(result)

# Get clients from Meraki
@threaded_tool
def get_clients(network_id: str, timespan: int = 86400, statuses: Optional[str] = None, per_page: int = CLIENTS_PER_PAGE, max_pages: int = CLIENTS_MAX_PAGES) -> str:
    """
    Get clients from a specific Meraki network (auto-paginates). The list may be incomplete.

    Args:
        network_id (str): The ID of the Meraki network.
        timespan (int): The timespan in seconds to get clients (default: 24 hours)
        statuses (str): Filter by status - 'Online', 'Offline', or None for all
        per_page (int): Clients per request (default: 25). Meraki omits more clients with larger
            pages; smaller ones (minimum 3) find more but are slower and can time out.
        max_pages (int): Maximum number of requests (default: 10)

    Returns:
        str: JSON object with the clients and a note on completeness.
    """
    per_page = max(3, per_page)
    max_pages = max(1, max_pages)
    kwargs = {"timespan": timespan, "perPage": per_page}
    if statuses:
        kwargs["statuses"] = [statuses]
    clients = fetch_network_clients(
        clients_dashboard.networks.getNetworkClients, network_id, total_pages=max_pages, **kwargs
    )
    return to_json({"_note": clients_note(per_page, max_pages, clients.page_failed), "_returned_items": len(clients), "clients": clients})

# Get client details
@threaded_tool
def get_client_details(network_id: str, client_id: str) -> str:
    """Get details for a specific client in a network"""
    client = dashboard.networks.getNetworkClient(network_id, client_id)
    return to_json(client)

# Get client usage history
@threaded_tool
def get_client_usage(network_id: str, client_id: str) -> str:
    """Get the usage history for a client"""
    usage = dashboard.networks.getNetworkClientUsageHistory(network_id, client_id)
    return to_json(usage)

# Get client policy from Meraki
@mcp.tool()
async def get_client_policy(network_id: str, client_id: str) -> str:
    """
    Get the policy for a specific client in a specific Meraki network.

    Args:
        network_id (str): The ID of the Meraki network.
        client_id (str): The ID (MAC address or client ID) of the client.

    Returns:
        str: JSON-formatted client policy.
    """
    policy = await asyncio.to_thread(
        dashboard.networks.getNetworkClientPolicy, network_id, client_id
    )
    return to_json(policy)

# Update client policy
@threaded_tool
def update_client_policy(network_id: str, client_id: str, device_policy: str, group_policy_id: Optional[str] = None) -> str:
    """Update policy for a client"""
    blocked = _guard_write("updateNetworkClientPolicy")
    if blocked:
        return blocked
    kwargs = {'devicePolicy': device_policy}
    if group_policy_id:
        kwargs['groupPolicyId'] = group_policy_id

    result = dashboard.networks.updateNetworkClientPolicy(network_id, client_id, **kwargs)
    return to_json(result)

# Get network traffic analysis
@threaded_tool
def get_network_traffic(network_id: str, timespan: int = 86400) -> str:
    """Get traffic analysis data for a network"""
    traffic = dashboard.networks.getNetworkTraffic(network_id, timespan=timespan)
    return to_json(traffic)

#######################
# DEVICE TOOLS        #
#######################

# Get device details
@mcp.tool()
async def get_device_details(serial: str) -> str:
    """Get details for a specific device by serial number"""
    device = await async_get_device(serial)
    return to_json(device)

# Update device
@mcp.tool()
async def update_device(serial: str, device_settings: DeviceUpdateSchema) -> str:
    """
    Update a device in the Meraki organization using a schema-validated model

    Args:
        serial: The serial number of the device to update
        device_settings: Device properties to update (name, tags, lat, lng, address, notes, etc.)

    Returns:
        Confirmation of the update with the new settings
    """
    blocked = _guard_write("updateDevice")
    if blocked:
        return blocked

    # Convert the Pydantic model to a dictionary and filter out None values
    update_dict = device_settings.model_dump(exclude_none=True)

    await async_update_device(serial, **update_dict)

    # Get the updated device details to return
    updated_device = await async_get_device(serial)

    return to_json({
        "status": "success",
        "message": f"Device {serial} updated",
        "updated_settings": update_dict,
        "current_device": updated_device
    })

# Claim devices into the Meraki organization
@threaded_tool
def claim_devices(network_id: str, serials: list[str]) -> str:
    """Claim one or more devices into a Meraki network"""
    blocked = _guard_write("claimNetworkDevices")
    if blocked:
        return blocked
    dashboard.networks.claimNetworkDevices(network_id, serials)
    return f"Devices {serials} claimed into network {network_id}"

# Remove device from network
@threaded_tool
def remove_device(network_id: str, serial: str, confirm_destructive_action: bool = False) -> str:
    """Remove a device from a network"""
    blocked = _guard_write("removeNetworkDevices", confirm_destructive_action)
    if blocked:
        return blocked
    dashboard.networks.removeNetworkDevices(network_id, serial)
    return f"Device {serial} removed from network {network_id}"

# Reboot device
@threaded_tool
def reboot_device(serial: str, confirm_destructive_action: bool = False) -> str:
    """Reboot a device"""
    blocked = _guard_write("rebootDevice", confirm_destructive_action)
    if blocked:
        return blocked
    result = dashboard.devices.rebootDevice(serial)
    return to_json(result)

# Get device clients
@threaded_tool
def get_device_clients(serial: str, timespan: int = 86400) -> str:
    """Get clients connected to a specific device"""
    clients = dashboard.devices.getDeviceClients(serial, timespan=timespan)
    return to_json(clients)

# Get device status
@threaded_tool
def get_device_status(serial: str, org_id: Optional[str] = None) -> str:
    """Get the current status of a device (online/offline/alerting, IPs, last reported time)"""
    organization_id = _organization_id_for_device(serial, org_id)
    statuses = dashboard.organizations.getOrganizationDevicesStatuses(
        organization_id, total_pages='all', serials=[serial]
    )
    return _single_device_result(statuses, serial, "No status found for this device in the organization")

# Get device uplink status
@threaded_tool
def get_device_uplink(serial: str, org_id: Optional[str] = None) -> str:
    """Get the uplink status of a device. Only MX, MG and Z series devices report uplinks."""
    organization_id = _organization_id_for_device(serial, org_id)
    uplinks = dashboard.organizations.getOrganizationUplinksStatuses(
        organization_id, total_pages='all', serials=[serial]
    )
    return _single_device_result(
        uplinks, serial, "No uplink status found. Only MX, MG and Z series devices report uplinks"
    )

#######################
# WIRELESS TOOLS      #
#######################

# Get wireless SSIDs
@mcp.tool()
async def get_wireless_ssids(network_id: str) -> str:
    """Get wireless SSIDs for a network"""
    ssids = await async_get_wireless_ssids(network_id)
    return to_json(ssids)

# Update wireless SSID
@mcp.tool()
async def update_wireless_ssid(network_id: str, ssid_number: str, ssid_settings: SsidUpdateSchema) -> str:
    """
    Update a wireless SSID with comprehensive schema validation

    Args:
        network_id: The ID of the network containing the SSID
        ssid_number: The number of the SSID to update
        ssid_settings: Comprehensive SSID settings following the Meraki schema

    Returns:
        The updated SSID configuration
    """
    blocked = _guard_write("updateNetworkWirelessSsid")
    if blocked:
        return blocked

    # Convert the Pydantic model to a dictionary and filter out None values
    update_dict = ssid_settings.model_dump(exclude_none=True)

    result = await async_update_wireless_ssid(network_id, ssid_number, **update_dict)
    return to_json(result)

# Get wireless settings
@threaded_tool
def get_wireless_settings(network_id: str) -> str:
    """Get wireless settings for a network"""
    settings = dashboard.wireless.getNetworkWirelessSettings(network_id)
    return to_json(settings)



#######################
# SWITCH TOOLS        #
#######################

# Get switch ports
@threaded_tool
def get_switch_ports(serial: str) -> str:
    """Get ports for a switch"""
    ports = dashboard.switch.getDeviceSwitchPorts(serial)
    return to_json(ports)

# Update switch port
@threaded_tool
def update_switch_port(serial: str, port_id: str, name: Optional[str] = None, tags: Optional[list[str]] = None, enabled: Optional[bool] = None, vlan: Optional[int] = None) -> str:
    """Update a switch port"""
    blocked = _guard_write("updateDeviceSwitchPort")
    if blocked:
        return blocked
    kwargs = _build_kwargs(name=name, tags=tags, enabled=enabled, vlan=vlan)
    result = dashboard.switch.updateDeviceSwitchPort(serial, port_id, **kwargs)
    return to_json(result)

# Get VLANs (the Meraki API defines VLANs on the network's MX security appliance)
@threaded_tool
def get_switch_vlans(network_id: str) -> str:
    """Get VLANs for a network. VLANs are defined on the network's MX security appliance and must be enabled there."""
    vlans = dashboard.appliance.getNetworkApplianceVlans(network_id)
    return to_json(vlans)

# Create switch VLAN
@threaded_tool
def create_switch_vlan(network_id: str, vlan_id: int, name: str, subnet: Optional[str] = None, appliance_ip: Optional[str] = None) -> str:
    """Create a VLAN on the network's MX security appliance. VLANs must be enabled on the appliance."""
    blocked = _guard_write("createNetworkApplianceVlan")
    if blocked:
        return blocked
    kwargs = {}
    if subnet:
        kwargs['subnet'] = subnet
    if appliance_ip:
        kwargs['applianceIp'] = appliance_ip

    result = dashboard.appliance.createNetworkApplianceVlan(network_id, str(vlan_id), name, **kwargs)
    return to_json(result)

#######################
# APPLIANCE TOOLS     #
#######################

# Get security center
@threaded_tool
def get_security_center(network_id: str, timespan: int = 86400, per_page: int = 100) -> str:
    """Get recent security events (IDS/IPS and malware) for a network.

    Args:
        network_id: The ID of the network
        timespan: Lookback window in seconds (default 1 day, max 365 days)
        per_page: Maximum number of events to return (3-1000, default 100)
    """
    security = dashboard.appliance.getNetworkApplianceSecurityEvents(
        network_id, timespan=timespan, perPage=per_page
    )
    return to_json(security)

# Get VPN status
@threaded_tool
def get_vpn_status(network_id: str) -> str:
    """Get VPN status for a network"""
    vpn_status = dashboard.appliance.getNetworkApplianceVpnSiteToSiteVpn(network_id)
    return to_json(vpn_status)

# Get firewall rules
@threaded_tool
def get_firewall_rules(network_id: str) -> str:
    """Get firewall rules for a network"""
    rules = dashboard.appliance.getNetworkApplianceFirewallL3FirewallRules(network_id)
    return to_json(rules)

# Update firewall rules
@threaded_tool
def update_firewall_rules(network_id: str, rules: List[FirewallRule]) -> str:
    """
    Update firewall rules for a network using schema-validated models

    Args:
        network_id: The ID of the network
        rules: List of firewall rules following the Meraki schema

    Returns:
        The updated firewall rules configuration
    """
    blocked = _guard_write("updateNetworkApplianceFirewallL3FirewallRules")
    if blocked:
        return blocked

    # Convert the list of Pydantic models to a list of dictionaries
    rules_dict = [rule.model_dump(exclude_none=True) for rule in rules]

    result = dashboard.appliance.updateNetworkApplianceFirewallL3FirewallRules(network_id, rules=rules_dict)
    return to_json(result)

#######################
# CAMERA TOOLS        #
#######################

# Get camera video settings
@threaded_tool
def get_camera_video_settings(serial: str) -> str:
    """Get video settings for a camera"""
    settings = dashboard.camera.getDeviceCameraVideoSettings(serial)
    return to_json(settings)

# Get camera quality and retention settings
@threaded_tool
def get_camera_quality_settings(network_id: str) -> str:
    """Get quality and retention settings for cameras in a network"""
    settings = dashboard.camera.getNetworkCameraQualityRetentionProfiles(network_id)
    return to_json(settings)

#######################
# ADVANCED ORGANIZATION TOOLS
#######################

# Get organization admins
@threaded_tool
def get_organization_admins(org_id: Optional[str] = None) -> str:
    """Get a list of organization admins"""
    organization_id = org_id or MERAKI_ORG_ID
    admins = dashboard.organizations.getOrganizationAdmins(organization_id)
    return to_json(admins)

# Create organization admin
@threaded_tool
def create_organization_admin(org_id: str, email: str, name: str, org_access: str, tags: Optional[list[str]] = None, networks: Optional[list[dict]] = None) -> str:
    """Create a new organization admin"""
    blocked = _guard_write("createOrganizationAdmin")
    if blocked:
        return blocked
    organization_id = org_id or MERAKI_ORG_ID
    kwargs = {
        'email': email,
        'name': name,
        'orgAccess': org_access
    }
    if tags:
        kwargs['tags'] = tags
    if networks:
        kwargs['networks'] = networks
    
    result = dashboard.organizations.createOrganizationAdmin(organization_id, **kwargs)
    return to_json(result)

# Get organization API requests
@threaded_tool
def get_organization_api_requests(org_id: Optional[str] = None, timespan: int = 86400) -> str:
    """Get organization API request history"""
    organization_id = org_id or MERAKI_ORG_ID
    requests = dashboard.organizations.getOrganizationApiRequests(organization_id, timespan=timespan, total_pages='all', perPage=1000)
    return to_json(requests)

# Get organization webhook logs
@threaded_tool
def get_organization_webhook_logs(org_id: Optional[str] = None, timespan: int = 86400) -> str:
    """Get organization webhook logs"""
    organization_id = org_id or MERAKI_ORG_ID
    logs = dashboard.organizations.getOrganizationWebhooksLogs(organization_id, timespan=timespan, total_pages='all', perPage=1000)
    return to_json(logs)

#######################
# ENHANCED NETWORK MONITORING
#######################

# Get network events
@threaded_tool
def get_network_events(network_id: str, timespan: int = 86400, per_page: int = 1000, product_type: Optional[str] = None, max_pages: int = 10) -> str:
    """
    Get the events of the last timespan seconds, newest first (auto-paginates)

    Args:
        network_id: The ID of the network
        timespan: Lookback window in seconds (default 1 day)
        per_page: Events per request (3-1000, default 1000)
        product_type: Required for networks with multiple device types (e.g., 'wireless', 'appliance', 'switch')
        max_pages: Maximum number of requests (default 10). "truncated" is true in the result
            when older events in the time window were left out because of it.
    """
    # The API has no time filter for events, so page back from now until the window is covered
    since = datetime.now(timezone.utc) - timedelta(seconds=timespan)
    kwargs = _build_kwargs(perPage=per_page, productType=product_type)
    events = []
    ending_before = None
    truncated = True
    for _ in range(max(1, max_pages)):
        page = dashboard.networks.getNetworkEvents(
            network_id, total_pages=1, **kwargs, **_build_kwargs(endingBefore=ending_before)
        ) or {}
        page_events = page.get("events") or []
        events += [e for e in page_events if _parse_time(e["occurredAt"]) >= since]
        page_start = page.get("pageStartAt")
        if not page_events or not page_start or page_start == ending_before or _parse_time(page_start) <= since:
            truncated = False
            break
        ending_before = page_start
    events.sort(key=lambda e: _parse_time(e["occurredAt"]), reverse=True)
    return to_json({"since": since.isoformat(), "truncated": truncated, "events": events})

# Get network event types
@threaded_tool
def get_network_event_types(network_id: str) -> str:
    """Get available network event types"""
    event_types = dashboard.networks.getNetworkEventsEventTypes(network_id)
    return to_json(event_types)

# Get network alerts history
@threaded_tool
def get_network_alerts_history(network_id: str, per_page: int = 100) -> str:
    """Get one page of the network's alerts history (3-1000 alerts, default 100). The API has no time filter."""
    alerts = dashboard.networks.getNetworkAlertsHistory(network_id, perPage=per_page)
    return to_json(alerts)

# Get network alerts settings
@threaded_tool
def get_network_alerts_settings(network_id: str) -> str:
    """Get network alerts settings"""
    settings = dashboard.networks.getNetworkAlertsSettings(network_id)
    return to_json(settings)

# Update network alerts settings
@threaded_tool
def update_network_alerts_settings(network_id: str, defaultDestinations: Optional[dict] = None, alerts: Optional[list[dict]] = None) -> str:
    """Update network alerts settings"""
    blocked = _guard_write("updateNetworkAlertsSettings")
    if blocked:
        return blocked
    kwargs = {}
    if defaultDestinations:
        kwargs['defaultDestinations'] = defaultDestinations
    if alerts:
        kwargs['alerts'] = alerts
    
    result = dashboard.networks.updateNetworkAlertsSettings(network_id, **kwargs)
    return to_json(result)

#######################
# LIVE DEVICE TOOLS
#######################

# Ping device
@threaded_tool
def ping_device(serial: str, target_ip: str, count: int = 5) -> str:
    """Ping a device from another device"""
    blocked = _guard_write("createDeviceLiveToolsPing")
    if blocked:
        return blocked
    result = dashboard.devices.createDeviceLiveToolsPing(serial, target_ip, count=count)
    return to_json(result)

# Get ping results
@threaded_tool
def get_device_ping_results(serial: str, ping_id: str) -> str:
    """Get results from a device ping test"""
    result = dashboard.devices.getDeviceLiveToolsPing(serial, ping_id)
    return to_json(result)

# Cable test device
@threaded_tool
def cable_test_device(serial: str, ports: list[str]) -> str:
    """Run cable test on device ports"""
    blocked = _guard_write("createDeviceLiveToolsCableTest")
    if blocked:
        return blocked
    result = dashboard.devices.createDeviceLiveToolsCableTest(serial, ports)
    return to_json(result)

# Get cable test results
@threaded_tool
def get_device_cable_test_results(serial: str, cable_test_id: str) -> str:
    """Get results from a device cable test"""
    result = dashboard.devices.getDeviceLiveToolsCableTest(serial, cable_test_id)
    return to_json(result)

# Blink device LEDs
@threaded_tool
def blink_device_leds(serial: str, duration: int = 5) -> str:
    """Blink device LEDs for identification"""
    blocked = _guard_write("blinkDeviceLeds")
    if blocked:
        return blocked
    result = dashboard.devices.blinkDeviceLeds(serial, duration=duration)
    return to_json(result)

# Wake on LAN
@threaded_tool
def wake_on_lan_device(serial: str, mac: str) -> str:
    """Send wake-on-LAN packet to a device"""
    blocked = _guard_write("createDeviceLiveToolsWakeOnLan")
    if blocked:
        return blocked
    result = dashboard.devices.createDeviceLiveToolsWakeOnLan(serial, mac)
    return to_json(result)

#######################
# ADVANCED WIRELESS TOOLS
#######################

# Get wireless RF profiles
@threaded_tool
def get_wireless_rf_profiles(network_id: str) -> str:
    """Get wireless RF profiles for a network"""
    profiles = dashboard.wireless.getNetworkWirelessRfProfiles(network_id)
    return to_json(profiles)

# Create wireless RF profile
@threaded_tool
def create_wireless_rf_profile(network_id: str, name: str, band_selection_type: str, client_balancing_enabled: Optional[bool] = None, min_bitrate_type: Optional[str] = None, ap_band_settings: Optional[dict] = None, two_four_ghz_settings: Optional[dict] = None, five_ghz_settings: Optional[dict] = None, six_ghz_settings: Optional[dict] = None, transmission: Optional[dict] = None, per_ssid_settings: Optional[dict] = None) -> str:
    """
    Create a wireless RF profile

    Args:
        network_id: The ID of the network
        name: Unique name of the profile
        band_selection_type: 'ssid' or 'ap'
        client_balancing_enabled: Steer clients to the best available access point
        min_bitrate_type: 'band' or 'ssid'
        ap_band_settings: Settings used when band_selection_type is 'ap' (e.g., {"bandOperationMode": "dual"})
        two_four_ghz_settings: 2.4 GHz radio settings (e.g., {"minPower": 5, "maxPower": 17})
        five_ghz_settings: 5 GHz radio settings
        six_ghz_settings: 6 GHz radio settings
        transmission: Radio transmission settings (e.g., {"enabled": true})
        per_ssid_settings: Radio settings by SSID number
    """
    blocked = _guard_write("createNetworkWirelessRfProfile")
    if blocked:
        return blocked
    kwargs = _build_kwargs(
        clientBalancingEnabled=client_balancing_enabled,
        minBitrateType=min_bitrate_type,
        apBandSettings=ap_band_settings,
        twoFourGhzSettings=two_four_ghz_settings,
        fiveGhzSettings=five_ghz_settings,
        sixGhzSettings=six_ghz_settings,
        transmission=transmission,
        perSsidSettings=per_ssid_settings,
    )
    result = dashboard.wireless.createNetworkWirelessRfProfile(network_id, name, bandSelectionType=band_selection_type, **kwargs)
    return to_json(result)

# Get wireless channel utilization
@threaded_tool
def get_wireless_channel_utilization(network_id: str, timespan: int = 86400) -> str:
    """Get wireless channel utilization history"""
    utilization = dashboard.wireless.getNetworkWirelessChannelUtilizationHistory(network_id, timespan=timespan)
    return to_json(utilization)

# Get wireless signal quality
@threaded_tool
def get_wireless_signal_quality(network_id: str, timespan: int = 86400) -> str:
    """Get wireless signal quality history"""
    quality = dashboard.wireless.getNetworkWirelessSignalQualityHistory(network_id, timespan=timespan)
    return to_json(quality)

# Get wireless connection stats
@threaded_tool
def get_wireless_connection_stats(network_id: str, timespan: int = 86400) -> str:
    """Get wireless connection statistics"""
    stats = dashboard.wireless.getNetworkWirelessConnectionStats(network_id, timespan=timespan)
    return to_json(stats)

# Get wireless client connectivity events
@threaded_tool
def get_wireless_client_connectivity_events(network_id: str, client_id: str, timespan: int = 86400) -> str:
    """Get wireless client connectivity events"""
    events = dashboard.wireless.getNetworkWirelessClientConnectivityEvents(network_id, client_id, timespan=timespan)
    return to_json(events)

#######################
# ADVANCED SWITCH TOOLS
#######################

# Get switch port statuses
@threaded_tool
def get_switch_port_statuses(serial: str) -> str:
    """Get switch port statuses"""
    statuses = dashboard.switch.getDeviceSwitchPortsStatuses(serial)
    return to_json(statuses)

# Cycle switch ports
@threaded_tool
def cycle_switch_ports(serial: str, ports: list[str], confirm_destructive_action: bool = False) -> str:
    """Cycle (restart) switch ports"""
    blocked = _guard_write("cycleDeviceSwitchPorts", confirm_destructive_action)
    if blocked:
        return blocked
    result = dashboard.switch.cycleDeviceSwitchPorts(serial, ports)
    return to_json(result)

# Get switch access control lists
@threaded_tool
def get_switch_access_control_lists(network_id: str) -> str:
    """Get switch access control lists"""
    acls = dashboard.switch.getNetworkSwitchAccessControlLists(network_id)
    return to_json(acls)

# Update switch access control lists
@threaded_tool
def update_switch_access_control_lists(network_id: str, rules: list[dict]) -> str:
    """Update switch access control lists"""
    blocked = _guard_write("updateNetworkSwitchAccessControlLists")
    if blocked:
        return blocked
    result = dashboard.switch.updateNetworkSwitchAccessControlLists(network_id, rules)
    return to_json(result)

# Get switch QoS rules
@threaded_tool
def get_switch_qos_rules(network_id: str) -> str:
    """Get switch QoS rules"""
    rules = dashboard.switch.getNetworkSwitchQosRules(network_id)
    return to_json(rules)

# Create switch QoS rule
@threaded_tool
def create_switch_qos_rule(network_id: str, vlan: int, protocol: str, src_port: int, src_port_range: Optional[str] = None, dst_port: Optional[int] = None, dst_port_range: Optional[str] = None, dscp: Optional[int] = None) -> str:
    """Create a switch QoS rule"""
    blocked = _guard_write("createNetworkSwitchQosRule")
    if blocked:
        return blocked
    kwargs = {
        'vlan': vlan,
        'protocol': protocol,
        'srcPort': src_port,
        **_build_kwargs(
            srcPortRange=src_port_range,
            dstPort=dst_port,
            dstPortRange=dst_port_range,
            dscp=dscp,
        )
    }
    result = dashboard.switch.createNetworkSwitchQosRule(network_id, **kwargs)
    return to_json(result)

#######################
# ADVANCED APPLIANCE TOOLS
#######################

# Get appliance VPN site-to-site status
@threaded_tool
def get_appliance_vpn_site_to_site(network_id: str) -> str:
    """Get appliance VPN site-to-site configuration"""
    vpn = dashboard.appliance.getNetworkApplianceVpnSiteToSiteVpn(network_id)
    return to_json(vpn)

# Update appliance VPN site-to-site
@threaded_tool
def update_appliance_vpn_site_to_site(network_id: str, mode: str, hubs: Optional[list[dict]] = None, subnets: Optional[list[dict]] = None) -> str:
    """Update appliance VPN site-to-site configuration"""
    blocked = _guard_write("updateNetworkApplianceVpnSiteToSiteVpn")
    if blocked:
        return blocked
    kwargs = {'mode': mode, **_build_kwargs(hubs=hubs, subnets=subnets)}
    result = dashboard.appliance.updateNetworkApplianceVpnSiteToSiteVpn(network_id, **kwargs)
    return to_json(result)

# Get appliance content filtering
@threaded_tool
def get_appliance_content_filtering(network_id: str) -> str:
    """Get appliance content filtering settings"""
    filtering = dashboard.appliance.getNetworkApplianceContentFiltering(network_id)
    return to_json(filtering)

# Update appliance content filtering
@threaded_tool
def update_appliance_content_filtering(network_id: str, allowed_url_patterns: Optional[list[str]] = None, blocked_url_patterns: Optional[list[str]] = None, blocked_url_categories: Optional[list[str]] = None, url_category_list_size: Optional[str] = None) -> str:
    """
    Update appliance content filtering settings

    Each list replaces the current one, so include the existing entries you want to keep
    (see get_appliance_content_filtering). An empty list clears it; omitted settings stay as they are.

    Args:
        network_id: The ID of the network
        allowed_url_patterns: URL patterns to allow (e.g., ["example.com"])
        blocked_url_patterns: URL patterns to block (e.g., ["example.org"])
        blocked_url_categories: IDs of the URL categories to block
        url_category_list_size: 'topSites' or 'fullList'
    """
    blocked = _guard_write("updateNetworkApplianceContentFiltering")
    if blocked:
        return blocked
    kwargs = _build_kwargs(
        allowedUrlPatterns=allowed_url_patterns,
        blockedUrlPatterns=blocked_url_patterns,
        blockedUrlCategories=blocked_url_categories,
        urlCategoryListSize=url_category_list_size,
    )
    if not kwargs:
        return to_json({
            "error": "Nothing to update",
            "hint": "Pass at least one of allowed_url_patterns, blocked_url_patterns, blocked_url_categories, url_category_list_size",
        })

    result = dashboard.appliance.updateNetworkApplianceContentFiltering(network_id, **kwargs)
    return to_json(result)

# Get appliance security events
@threaded_tool
def get_appliance_security_events(network_id: str, timespan: int = 86400) -> str:
    """Get appliance security events"""
    events = dashboard.appliance.getNetworkApplianceSecurityEvents(network_id, timespan=timespan)
    return to_json(events)

# Get appliance traffic shaping
@threaded_tool
def get_appliance_traffic_shaping(network_id: str) -> str:
    """Get appliance traffic shaping settings"""
    shaping = dashboard.appliance.getNetworkApplianceTrafficShaping(network_id)
    return to_json(shaping)

# Update appliance traffic shaping
@threaded_tool
def update_appliance_traffic_shaping(network_id: str, global_bandwidth_limits: Optional[dict] = None) -> str:
    """Update appliance traffic shaping settings"""
    blocked = _guard_write("updateNetworkApplianceTrafficShaping")
    if blocked:
        return blocked
    kwargs = {}
    if global_bandwidth_limits:
        kwargs['globalBandwidthLimits'] = global_bandwidth_limits
    
    result = dashboard.appliance.updateNetworkApplianceTrafficShaping(network_id, **kwargs)
    return to_json(result)

#######################
# CAMERA TOOLS
#######################

# Get camera analytics live
@threaded_tool
def get_camera_analytics_live(serial: str) -> str:
    """Get live camera analytics"""
    analytics = dashboard.camera.getDeviceCameraAnalyticsLive(serial)
    return to_json(analytics)

# Get camera analytics overview
@threaded_tool
def get_camera_analytics_overview(serial: str, timespan: int = 86400) -> str:
    """Get camera analytics overview"""
    overview = dashboard.camera.getDeviceCameraAnalyticsOverview(serial, timespan=timespan)
    return to_json(overview)

# Get camera analytics zones
@threaded_tool
def get_camera_analytics_zones(serial: str) -> str:
    """Get camera analytics zones"""
    zones = dashboard.camera.getDeviceCameraAnalyticsZones(serial)
    return to_json(zones)

# Generate camera snapshot
@threaded_tool
def generate_camera_snapshot(serial: str, timestamp: Optional[str] = None) -> str:
    """Generate a camera snapshot"""
    blocked = _guard_write("generateDeviceCameraSnapshot")
    if blocked:
        return blocked
    kwargs = {}
    if timestamp:
        kwargs['timestamp'] = timestamp
    
    result = dashboard.camera.generateDeviceCameraSnapshot(serial, **kwargs)
    return to_json(result)

# Get camera sense
@threaded_tool
def get_camera_sense(serial: str) -> str:
    """Get camera sense configuration"""
    sense = dashboard.camera.getDeviceCameraSense(serial)
    return to_json(sense)

# Update camera sense
@threaded_tool
def update_camera_sense(serial: str, sense_enabled: Optional[bool] = None, mqtt_broker_id: Optional[str] = None, audio_detection: Optional[dict] = None) -> str:
    """Update camera sense configuration"""
    blocked = _guard_write("updateDeviceCameraSense")
    if blocked:
        return blocked
    kwargs = {}
    if sense_enabled is not None:
        kwargs['senseEnabled'] = sense_enabled
    if mqtt_broker_id:
        kwargs['mqttBrokerId'] = mqtt_broker_id
    if audio_detection:
        kwargs['audioDetection'] = audio_detection
    
    result = dashboard.camera.updateDeviceCameraSense(serial, **kwargs)
    return to_json(result)

#######################
# NETWORK AUTOMATION TOOLS
#######################

# Create action batch
@threaded_tool
def create_action_batch(org_id: str, actions: list[dict], confirmed: bool = True, synchronous: bool = False, confirm_destructive_action: bool = False) -> str:
    """
    Create an action batch for bulk operations

    Batches with an operation that deletes, removes or disrupts something (e.g. "destroy")
    need confirm_destructive_action=true, which is separate from Meraki's own `confirmed` flag.
    """
    blocked = _guard_write("createOrganizationActionBatch", confirm_destructive_action, {"actions": actions})
    if blocked:
        return blocked
    organization_id = org_id or MERAKI_ORG_ID
    result = dashboard.organizations.createOrganizationActionBatch(organization_id, actions, confirmed=confirmed, synchronous=synchronous)
    return to_json(result)

# Get action batch status
@threaded_tool
def get_action_batch_status(org_id: str, batch_id: str) -> str:
    """Get action batch status"""
    organization_id = org_id or MERAKI_ORG_ID
    status = dashboard.organizations.getOrganizationActionBatch(organization_id, batch_id)
    return to_json(status)

# Get action batches
@threaded_tool
def get_action_batches(org_id: Optional[str] = None) -> str:
    """Get all action batches for an organization"""
    organization_id = org_id or MERAKI_ORG_ID
    batches = dashboard.organizations.getOrganizationActionBatches(organization_id)
    return to_json(batches)

# Define resources
#Add a dynamic greeting resource
@mcp.resource("greeting: //{name}")
def greeting(name: str) -> str:
    """Greet a user by name"""
    return f"Hello {name}!"

# Module-level ASGI app for HTTP transports, also usable with an external uvicorn.
# It requires "Authorization: Bearer <MCP_AUTH_TOKEN>" when MCP_AUTH_TOKEN is set.
app = mcp.http_app(MCP_TRANSPORT) if MCP_TRANSPORT in HTTP_TRANSPORTS else None

if __name__ == "__main__":
    transport = normalize_transport(MCP_TRANSPORT)
    print(f"Starting Meraki Magic MCP ({transport} transport)", file=sys.stderr)
    if app is not None:
        auth = "bearer token required" if get_auth_token() else "no authentication"
        print(f"Listening on {MCP_HOST}:{MCP_PORT} ({auth})", file=sys.stderr)
        serve_http(app, MCP_HOST, MCP_PORT)
    else:
        mcp.run(transport=transport)
