targetScope = 'resourceGroup'

@description('Confirmed demo environment name.')
param environmentName string

@allowed(['westus3'])
param location string

@description('Approved non-overlapping private VNet allocation. Dry-run candidates are not deployment approval.')
param vnetAddressPrefix string

@description('Dedicated /26 Container Apps subnet inside the approved VNet allocation.')
param appsSubnetPrefix string

@description('Existing workspace ARM ID; no workspace keys are read or exported.')
param workspaceResourceId string

var tags = {
  demo: 'contoso-field-agent'
  'azd-env-name': environmentName
  'cfa-component': 'tools-network'
}

resource toolsVnet 'Microsoft.Network/virtualNetworks@2024-07-01' = {
  name: 'vnet-${environmentName}-tools'
  location: location
  tags: tags
  properties: {
    addressSpace: {
      addressPrefixes: [
        vnetAddressPrefix
      ]
    }
  }
}

resource appsSubnet 'Microsoft.Network/virtualNetworks/subnets@2024-07-01' = {
  parent: toolsVnet
  name: 'snet-containerapps'
  properties: {
    addressPrefix: appsSubnetPrefix
    delegations: [
      {
        name: 'container-apps'
        properties: {
          serviceName: 'Microsoft.App/environments'
        }
      }
    ]
    serviceEndpoints: [
      {
        service: 'Microsoft.Storage'
        locations: [
          location
        ]
      }
    ]
  }
}

resource toolsEnvironment 'Microsoft.App/managedEnvironments@2026-07-01' = {
  name: 'cae-${environmentName}-tools'
  location: location
  tags: tags
  properties: {
    infrastructureResourceGroup: 'rg-${environmentName}-tools-infra'
    appLogsConfiguration: {
      destination: 'azure-monitor'
    }
    vnetConfiguration: {
      infrastructureSubnetId: appsSubnet.id
      internal: false
    }
    publicNetworkAccess: 'Enabled'
    zoneRedundant: false
    workloadProfiles: [
      {
        name: 'Consumption'
        workloadProfileType: 'Consumption'
      }
    ]
    peerTrafficConfiguration: {
      encryption: {
        enabled: true
      }
    }
  }
}

resource diagnostics 'Microsoft.Insights/diagnosticSettings@2021-05-01-preview' = {
  name: 'to-existing-workspace'
  scope: toolsEnvironment
  properties: {
    workspaceId: workspaceResourceId
    logAnalyticsDestinationType: 'Dedicated'
    logs: [
      {
        category: 'ContainerAppConsoleLogs'
        enabled: true
      }
      {
        category: 'ContainerAppSystemLogs'
        enabled: true
      }
    ]
  }
}

output TOOLS_CONTAINER_APPS_ENVIRONMENT_ID string = toolsEnvironment.id
output TOOLS_CONTAINER_APPS_SUBNET_ID string = appsSubnet.id
