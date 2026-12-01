targetScope = 'resourceGroup'

@description('Environment prefix used in resource names.')
param name string

@description('Azure region for supporting resources.')
param location string

@description('Tags applied to every taggable resource.')
param tags object

@description('Lowercase alphanumeric uniqueness token supplied by the root template.')
param resourceToken string

@description('Object ID of the signed-in developer.')
param developerPrincipalId string

param developerClientIp string
param toolsVnetAddressPrefix string
param toolsAppsSubnetPrefix string

@description('Name of the Foundry account in this resource group.')
param foundryAccountName string

@description('Object ID of the Foundry project system-assigned identity.')
param projectPrincipalId string

@description('Name of the Log Analytics workspace in this resource group.')
param workspaceName string

@description('Resource ID of the Log Analytics workspace used for diagnostics.')
param workspaceResourceId string

@description('Name of Application Insights in this resource group.')
param appInsightsName string

var roles = loadJsonContent('../roles.json')
var storageAccountName = 'stcfa${resourceToken}'
var searchServiceName = 'srch-${name}-${resourceToken}'
var containerRegistryName = 'acrcfa${resourceToken}'
var tableNames = [
  'assets'
  'workorders'
  'parts'
  'stock'
  'crew'
  'jobs'
  'travel'
  'vibration'
  'orders'
  'schedule'
  'idempotency'
]

// Tagged module READMEs and sources: https://github.com/Azure/bicep-registry-modules.
module storage 'br/public:avm/res/storage/storage-account:0.33.1' = {
  name: '${deployment().name}-storage'
  params: {
    name: storageAccountName
    location: location
    tags: tags
    enableTelemetry: false
    kind: 'StorageV2'
    skuName: 'Standard_LRS'
    allowSharedKeyAccess: false
    defaultToOAuthAuthentication: true
    allowBlobPublicAccess: false
    supportsHttpsTrafficOnly: true
    minimumTlsVersion: 'TLS1_2'
    publicNetworkAccess: 'Enabled'
    // Search's system identity may read blobs as a trusted service; not Tables.
    // https://learn.microsoft.com/azure/search/search-indexer-howto-access-trusted-service-exception
    networkAcls: {
      defaultAction: 'Deny'
      bypass: 'AzureServices'
      ipRules: [
        { action: 'Allow', value: developerClientIp }
      ]
      virtualNetworkRules: [
        { action: 'Allow', id: environment.outputs.TOOLS_CONTAINER_APPS_SUBNET_ID }
      ]
    }
    blobServices: {
      containers: [
        {
          name: 'manuals'
          publicAccess: 'None'
        }
      ]
    }
    tableServices: {
      tables: [for tableName in tableNames: { name: tableName }]
    }
  }
}

module search 'br/public:avm/res/search/search-service:0.13.0' = {
  name: '${deployment().name}-search'
  params: {
    name: searchServiceName
    location: location
    tags: tags
    enableTelemetry: false
    sku: 'basic'
    replicaCount: 1
    partitionCount: 1
    disableLocalAuth: true
    managedIdentities: {
      systemAssigned: true
    }
    // Free semantic ranker is supported on Basic; Phase 5 owns knowledge sources/bases.
    semanticSearch: 'free'
    publicNetworkAccess: 'Enabled'
  }
}

// This published AVM version deploys registry API 2025-06-01-preview, not its 2025-04-01 input type.
module registry 'br/public:avm/res/container-registry/registry:0.13.1' = {
  name: '${deployment().name}-registry'
  params: {
    name: containerRegistryName
    location: location
    tags: tags
    enableTelemetry: false
    acrSku: 'Basic'
    acrAdminUserEnabled: false
    anonymousPullEnabled: false
    roleAssignmentMode: 'LegacyRegistryPermissions'
    azureADAuthenticationAsArmPolicyStatus: 'enabled'
    publicNetworkAccess: 'Enabled'
    networkRuleSetDefaultAction: 'Allow'
  }
}

module environment '../tools-network.bicep' = {
  name: '${deployment().name}-environment'
  params: {
    environmentName: name
    location: location
    workspaceResourceId: workspaceResourceId
    vnetAddressPrefix: toolsVnetAddressPrefix
    appsSubnetPrefix: toolsAppsSubnetPrefix
  }
}

module toolsIdentity 'br/public:avm/res/managed-identity/user-assigned-identity:0.6.0' = {
  name: '${deployment().name}-tools-identity'
  params: {
    name: 'id-cfa-tools'
    location: location
    tags: tags
    enableTelemetry: false
  }
}

module serviceInference './service-inference-access.bicep' = {
  name: '${deployment().name}-service-inference'
  params: {
    foundryAccountName: foundryAccountName
    projectName: 'field'
    toolsIdentityName: 'id-cfa-tools'
    toolsIdentityPrincipalId: toolsIdentity.outputs.principalId
  }
}

// No secret values enter ARM parameters or outputs. The attendee creates the key separately.
// https://learn.microsoft.com/azure/templates/microsoft.keyvault/2025-05-01/vaults
resource vault 'Microsoft.KeyVault/vaults@2025-05-01' = {
  name: 'kv-cfa-${resourceToken}'
  location: location
  tags: tags
  properties: {
    tenantId: tenant().tenantId
    sku: { family: 'A', name: 'standard' }
    enableRbacAuthorization: true
    enableSoftDelete: true
    enablePurgeProtection: true
    softDeleteRetentionInDays: 7
    enabledForDeployment: false
    enabledForDiskEncryption: false
    enabledForTemplateDeployment: false
    publicNetworkAccess: 'Enabled'
    networkAcls: {
      defaultAction: 'Deny'
      bypass: 'None'
      ipRules: [{ value: developerClientIp }]
      virtualNetworkRules: []
    }
  }
}

resource developerSecretsOfficer 'Microsoft.Authorization/roleAssignments@2022-04-01' = {
  name: guid(vault.id, developerPrincipalId, 'b86a8fe4-44ce-4948-aee5-eccb2c155cd7')
  scope: vault
  properties: {
    principalId: developerPrincipalId
    principalType: 'User'
    roleDefinitionId: subscriptionResourceId('Microsoft.Authorization/roleDefinitions', 'b86a8fe4-44ce-4948-aee5-eccb2c155cd7')
  }
}

resource foundryAccount 'Microsoft.CognitiveServices/accounts@2025-06-01' existing = {
  name: foundryAccountName
}

resource workspace 'Microsoft.OperationalInsights/workspaces@2025-02-01' existing = {
  name: workspaceName
}

resource appInsights 'Microsoft.Insights/components@2020-02-02' existing = {
  name: appInsightsName
}

resource storageAccount 'Microsoft.Storage/storageAccounts@2025-06-01' existing = {
  name: storageAccountName
}

resource searchService 'Microsoft.Search/searchServices@2025-05-01' existing = {
  name: searchServiceName
}

resource containerRegistry 'Microsoft.ContainerRegistry/registries@2025-04-01' existing = {
  name: containerRegistryName
}

var principalIds = {
  developer: developerPrincipalId
  project: projectPrincipalId
  search: search.outputs.systemAssignedMIPrincipalId!
  tools: toolsIdentity.outputs.principalId
}

// Names use stable identity resource IDs; only authorization uses live principal IDs.
// Recreating an identity at the same resource ID requires separately approved RBAC replacement.
var principalNameKeys = {
  developer: developerPrincipalId
  project: resourceId('Microsoft.CognitiveServices/accounts/projects', foundryAccountName, 'field')
  search: searchService.id
  tools: resourceId('Microsoft.ManagedIdentity/userAssignedIdentities', 'id-cfa-tools')
}

var assignments = [
  {
    scope: foundryAccount.id
    principal: 'developer'
    roleDefinitionId: roles.foundry_user
  }
  {
    scope: foundryAccount.id
    principal: 'developer'
    roleDefinitionId: roles.foundry_project_manager
  }
  {
    scope: foundryAccount.id
    principal: 'project'
    roleDefinitionId: roles.foundry_user
  }
  {
    scope: resourceId('Microsoft.Search/searchServices', searchServiceName)
    principal: 'developer'
    roleDefinitionId: roles.search_index_contributor
  }
  {
    scope: resourceId('Microsoft.Search/searchServices', searchServiceName)
    principal: 'developer'
    roleDefinitionId: roles.search_service_contributor
  }
  {
    scope: resourceId('Microsoft.Storage/storageAccounts', storageAccountName)
    principal: 'developer'
    roleDefinitionId: roles.blob_contributor
  }
  {
    scope: resourceId('Microsoft.Storage/storageAccounts', storageAccountName)
    principal: 'developer'
    roleDefinitionId: roles.table_contributor
  }
  {
    scope: workspace.id
    principal: 'developer'
    roleDefinitionId: roles.log_analytics_reader
  }
  {
    scope: resourceId('Microsoft.Search/searchServices', searchServiceName)
    principal: 'project'
    roleDefinitionId: roles.search_index_reader
  }
  {
    scope: resourceId('Microsoft.Storage/storageAccounts', storageAccountName)
    principal: 'project'
    roleDefinitionId: roles.blob_reader
  }
  {
    scope: resourceId('Microsoft.ContainerRegistry/registries', containerRegistryName)
    principal: 'project'
    roleDefinitionId: roles.acr_pull
  }
  {
    scope: workspace.id
    principal: 'project'
    roleDefinitionId: roles.log_analytics_data_reader
  }
  {
    scope: appInsights.id
    principal: 'project'
    roleDefinitionId: roles.reader
  }
  {
    scope: resourceId('Microsoft.Storage/storageAccounts', storageAccountName)
    principal: 'search'
    roleDefinitionId: roles.blob_reader
  }
  {
    scope: foundryAccount.id
    principal: 'search'
    roleDefinitionId: roles.cognitive_services_user
  }
  {
    scope: resourceId('Microsoft.Storage/storageAccounts', storageAccountName)
    principal: 'tools'
    roleDefinitionId: roles.table_contributor
  }
  {
    scope: resourceId('Microsoft.ContainerRegistry/registries', containerRegistryName)
    principal: 'tools'
    roleDefinitionId: roles.acr_pull
  }
]

var foundryAssignments = filter(assignments, assignment => assignment.scope == foundryAccount.id)
var searchAssignments = filter(assignments, assignment => assignment.scope == searchService.id)
var storageAssignments = filter(assignments, assignment => assignment.scope == storageAccount.id)
var registryAssignments = filter(assignments, assignment => assignment.scope == containerRegistry.id)
var workspaceAssignments = filter(assignments, assignment => assignment.scope == workspace.id)
var appInsightsAssignments = filter(assignments, assignment => assignment.scope == appInsights.id)

// Native assignments avoid the AVM RBAC wrapper's internal guid(resourceId, principalId, role) name.
resource foundryRoleAssignments 'Microsoft.Authorization/roleAssignments@2022-04-01' = [
  for assignment in foundryAssignments: {
    name: guid(assignment.scope, principalNameKeys[assignment.principal], assignment.roleDefinitionId)
    scope: foundryAccount
    properties: {
      principalId: principalIds[assignment.principal]
      principalType: assignment.principal == 'developer' ? 'User' : 'ServicePrincipal'
      roleDefinitionId: subscriptionResourceId('Microsoft.Authorization/roleDefinitions', assignment.roleDefinitionId)
    }
  }
]

resource searchRoleAssignments 'Microsoft.Authorization/roleAssignments@2022-04-01' = [
  for assignment in searchAssignments: {
    name: guid(assignment.scope, principalNameKeys[assignment.principal], assignment.roleDefinitionId)
    scope: searchService
    properties: {
      principalId: principalIds[assignment.principal]
      principalType: assignment.principal == 'developer' ? 'User' : 'ServicePrincipal'
      roleDefinitionId: subscriptionResourceId('Microsoft.Authorization/roleDefinitions', assignment.roleDefinitionId)
    }
  }
]

resource storageRoleAssignments 'Microsoft.Authorization/roleAssignments@2022-04-01' = [
  for assignment in storageAssignments: {
    name: guid(assignment.scope, principalNameKeys[assignment.principal], assignment.roleDefinitionId)
    scope: storageAccount
    properties: {
      principalId: principalIds[assignment.principal]
      principalType: assignment.principal == 'developer' ? 'User' : 'ServicePrincipal'
      roleDefinitionId: subscriptionResourceId('Microsoft.Authorization/roleDefinitions', assignment.roleDefinitionId)
    }
    dependsOn: [
      storage
    ]
  }
]

resource registryRoleAssignments 'Microsoft.Authorization/roleAssignments@2022-04-01' = [
  for assignment in registryAssignments: {
    name: guid(assignment.scope, principalNameKeys[assignment.principal], assignment.roleDefinitionId)
    scope: containerRegistry
    properties: {
      principalId: principalIds[assignment.principal]
      principalType: assignment.principal == 'developer' ? 'User' : 'ServicePrincipal'
      roleDefinitionId: subscriptionResourceId('Microsoft.Authorization/roleDefinitions', assignment.roleDefinitionId)
    }
    dependsOn: [
      registry
    ]
  }
]

resource workspaceRoleAssignments 'Microsoft.Authorization/roleAssignments@2022-04-01' = [
  for assignment in workspaceAssignments: {
    name: guid(assignment.scope, principalNameKeys[assignment.principal], assignment.roleDefinitionId)
    scope: workspace
    properties: {
      principalId: principalIds[assignment.principal]
      principalType: assignment.principal == 'developer' ? 'User' : 'ServicePrincipal'
      roleDefinitionId: subscriptionResourceId('Microsoft.Authorization/roleDefinitions', assignment.roleDefinitionId)
    }
  }
]

resource appInsightsRoleAssignments 'Microsoft.Authorization/roleAssignments@2022-04-01' = [
  for assignment in appInsightsAssignments: {
    name: guid(assignment.scope, principalNameKeys[assignment.principal], assignment.roleDefinitionId)
    scope: appInsights
    properties: {
      principalId: principalIds[assignment.principal]
      principalType: assignment.principal == 'developer' ? 'User' : 'ServicePrincipal'
      roleDefinitionId: subscriptionResourceId('Microsoft.Authorization/roleDefinitions', assignment.roleDefinitionId)
    }
  }
]

output storageName string = storage.outputs.name
output storageId string = storage.outputs.resourceId
output tableEndpoint string = storage.outputs.serviceEndpoints.table
output searchName string = search.outputs.name
output searchId string = search.outputs.resourceId
output searchEndpoint string = search.outputs.endpoint
output registryName string = registry.outputs.name
output registryId string = registry.outputs.resourceId
output registryEndpoint string = registry.outputs.loginServer
output environmentName string = 'cae-${name}-tools'
output environmentId string = environment.outputs.TOOLS_CONTAINER_APPS_ENVIRONMENT_ID
output toolsSubnetId string = environment.outputs.TOOLS_CONTAINER_APPS_SUBNET_ID
output vaultId string = vault.id
output vaultEndpoint string = vault.properties.vaultUri!
output toolsIdentityId string = toolsIdentity.outputs.resourceId
output toolsIdentityClientId string = toolsIdentity.outputs.clientId
output toolsIdentityPrincipalId string = toolsIdentity.outputs.principalId
var foundryRoleAssignmentIds = [for (assignment, index) in foundryAssignments: foundryRoleAssignments[index].id]
var searchRoleAssignmentIds = [for (assignment, index) in searchAssignments: searchRoleAssignments[index].id]
var storageRoleAssignmentIds = [for (assignment, index) in storageAssignments: storageRoleAssignments[index].id]
var registryRoleAssignmentIds = [for (assignment, index) in registryAssignments: registryRoleAssignments[index].id]
var workspaceRoleAssignmentIds = [for (assignment, index) in workspaceAssignments: workspaceRoleAssignments[index].id]
var appInsightsRoleAssignmentIds = [for (assignment, index) in appInsightsAssignments: appInsightsRoleAssignments[index].id]
output roleAssignmentIds array = concat(
  foundryRoleAssignmentIds,
  searchRoleAssignmentIds,
  storageRoleAssignmentIds,
  registryRoleAssignmentIds,
  workspaceRoleAssignmentIds,
  appInsightsRoleAssignmentIds
)
