targetScope = 'resourceGroup'

@description('Environment prefix containing only alphanumeric characters and hyphens.')
@minLength(1)
@maxLength(32)
param name string

@description('Azure region for the foundation resources.')
param location string

@description('Resource tags, including demo and azd-env-name, supplied by the root template.')
param tags object

@description('Globally unique lowercase alphanumeric naming suffix supplied by the root template.')
@minLength(1)
@maxLength(13)
param resourceToken string

var accountResourceName = toLower('aif-${name}-${resourceToken}')
var workspaceResourceName = toLower('log-${name}-${resourceToken}')
var appInsightsResourceName = toLower('appi-${name}-${resourceToken}')

module foundry 'br/public:avm/res/cognitive-services/account:0.19.1' = {
  name: 'foundry-account'
  params: {
    name: accountResourceName
    location: location
    tags: tags
    kind: 'AIServices'
    sku: 'S0'
    allowProjectManagement: true
    customSubDomainName: accountResourceName
    managedIdentities: {
      systemAssigned: true
    }
    disableLocalAuth: true
    publicNetworkAccess: 'Enabled'
    restrictOutboundNetworkAccess: false
    enableTelemetry: false
  }
}

resource foundryAccount 'Microsoft.CognitiveServices/accounts@2025-06-01' existing = {
  name: accountResourceName
}

// AVM 0.19.1 exposes the account features but has no project child module.
// Schema: https://learn.microsoft.com/azure/templates/microsoft.cognitiveservices/2026-09-01/accounts/projects
resource project 'Microsoft.CognitiveServices/accounts/projects@2026-09-01' = {
  parent: foundryAccount
  name: 'field'
  location: location
  tags: tags
  identity: {
    type: 'SystemAssigned'
  }
  properties: {
    displayName: 'field'
    description: 'Contoso field service agent project'
  }
  dependsOn: [
    foundry
  ]
}

module workspace 'br/public:avm/res/operational-insights/workspace:0.16.1' = {
  name: 'log-analytics'
  params: {
    name: workspaceResourceName
    location: location
    tags: tags
    skuName: 'PerGB2018'
    dataRetention: 30
    forceCmkForQuery: false
    features: {
      disableLocalAuth: true
    }
    enableTelemetry: false
  }
}

module appInsights 'br/public:avm/res/insights/component:0.8.0' = {
  name: 'application-insights'
  params: {
    name: appInsightsResourceName
    location: location
    tags: tags
    kind: 'web'
    applicationType: 'web'
    workspaceResourceId: workspace.outputs.resourceId
    retentionInDays: 30
    disableIpMasking: false
    enableTelemetry: false
  }
}

// The official starter uses ApiKey with the connection string, not an ingestion URL or instrumentation key.
// https://github.com/Azure-Samples/azd-ai-starter-basic/blob/main/infra/core/ai/ai-project.bicep
// The module output defers credential resolution until creation; an existing-resource lookup runs too early.
resource appInsightsConnection 'Microsoft.CognitiveServices/accounts/projects/connections@2026-09-01' = {
  parent: project
  name: 'application-insights'
  properties: {
    category: 'AppInsights'
    authType: 'ApiKey'
    target: appInsights.outputs.resourceId
    isSharedToAll: true
    credentials: {
      key: appInsights.outputs.connectionString
    }
    metadata: {
      ApiType: 'Azure'
      ResourceId: appInsights.outputs.resourceId
    }
  }
}

output foundryAccountName string = foundry.outputs.name
output foundryAccountId string = foundry.outputs.resourceId
output projectName string = project.name
output projectId string = project.id
// The official starter reads the service-returned endpoint using this key.
output projectEndpoint string = project.properties.endpoints['AI Foundry API']
output projectPrincipalId string = project.identity.principalId
output workspaceName string = workspace.outputs.name
output workspaceResourceId string = workspace.outputs.resourceId
output appInsightsName string = appInsights.outputs.name
output appInsightsResourceId string = appInsights.outputs.resourceId
