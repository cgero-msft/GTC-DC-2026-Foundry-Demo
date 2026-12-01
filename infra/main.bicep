targetScope = 'subscription'

@minLength(1)
@maxLength(24)
param environmentName string

@allowed(['westus3'])
param location string

@description('Object ID of the human-confirmed developer; supplied through the local azd environment.')
param developerPrincipalId string

@description('Attendee public IPv4 address (not a CIDR); required for developer data-plane access. Never use 0.0.0.0.')
@minLength(7)
@maxLength(15)
param developerClientIp string

@description('Private allocation for the dedicated tools network; choose non-overlapping ranges.')
param toolsVnetAddressPrefix string = '10.43.0.0/23'
param toolsAppsSubnetPrefix string = '10.43.0.0/26'

var resourceToken = take(uniqueString(subscription().subscriptionId, environmentName, location), 8)
var tags = {
  demo: 'contoso-field-agent'
  'azd-env-name': environmentName
}

resource resourceGroup 'Microsoft.Resources/resourceGroups@2025-04-01' = {
  name: 'rg-${environmentName}'
  location: location
  tags: tags
}

module core './modules/core.bicep' = {
  name: 'cfa-core'
  scope: resourceGroup
  params: {
    name: environmentName
    location: location
    tags: tags
    resourceToken: resourceToken
  }
}

module support './modules/support.bicep' = {
  name: 'cfa-support'
  scope: resourceGroup
  params: {
    name: environmentName
    location: location
    tags: tags
    resourceToken: resourceToken
    developerPrincipalId: developerPrincipalId
    developerClientIp: developerClientIp
    toolsVnetAddressPrefix: toolsVnetAddressPrefix
    toolsAppsSubnetPrefix: toolsAppsSubnetPrefix
    foundryAccountName: core.outputs.foundryAccountName
    projectPrincipalId: core.outputs.projectPrincipalId
    workspaceName: core.outputs.workspaceName
    workspaceResourceId: core.outputs.workspaceResourceId
    appInsightsName: core.outputs.appInsightsName
  }
}

output AZURE_RESOURCE_GROUP string = resourceGroup.name
output AZURE_AI_ACCOUNT_NAME string = core.outputs.foundryAccountName
output AZURE_AI_ACCOUNT_ID string = core.outputs.foundryAccountId
output AZURE_AI_PROJECT_NAME string = core.outputs.projectName
output AZURE_AI_PROJECT_ID string = core.outputs.projectId
output AZURE_AI_PROJECT_ENDPOINT string = core.outputs.projectEndpoint
output AZURE_AI_PROJECT_PRINCIPAL_ID string = core.outputs.projectPrincipalId
output AZURE_LOG_ANALYTICS_WORKSPACE_NAME string = core.outputs.workspaceName
output AZURE_LOG_ANALYTICS_WORKSPACE_RESOURCE_ID string = core.outputs.workspaceResourceId
output APPLICATIONINSIGHTS_NAME string = core.outputs.appInsightsName
output APPLICATIONINSIGHTS_RESOURCE_ID string = core.outputs.appInsightsResourceId
output STORAGE_ACCOUNT_NAME string = support.outputs.storageName
output STORAGE_ACCOUNT_ID string = support.outputs.storageId
output STORAGE_TABLE_ENDPOINT string = support.outputs.tableEndpoint
output SEARCH_SERVICE_NAME string = support.outputs.searchName
output SEARCH_SERVICE_ID string = support.outputs.searchId
output SEARCH_ENDPOINT string = support.outputs.searchEndpoint
output AZURE_CONTAINER_REGISTRY_NAME string = support.outputs.registryName
output AZURE_CONTAINER_REGISTRY_ID string = support.outputs.registryId
output AZURE_CONTAINER_REGISTRY_ENDPOINT string = support.outputs.registryEndpoint
output AZURE_CONTAINER_APPS_ENVIRONMENT_NAME string = support.outputs.environmentName
output AZURE_CONTAINER_APPS_ENVIRONMENT_ID string = support.outputs.environmentId
output TOOLS_IDENTITY_ID string = support.outputs.toolsIdentityId
output TOOLS_IDENTITY_CLIENT_ID string = support.outputs.toolsIdentityClientId
output TOOLS_IDENTITY_PRINCIPAL_ID string = support.outputs.toolsIdentityPrincipalId
output AZURE_KEY_VAULT_ID string = support.outputs.vaultId
output AZURE_KEY_VAULT_ENDPOINT string = support.outputs.vaultEndpoint
output TOOLS_CONTAINER_APPS_SUBNET_ID string = support.outputs.toolsSubnetId
