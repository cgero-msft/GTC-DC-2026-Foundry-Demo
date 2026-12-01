targetScope = 'resourceGroup'

@description('Name of the existing Foundry account in the deployment resource group.')
@minLength(1)
param accountName string

@description('ARM resource ID of the existing approved Log Analytics workspace. No keys are read.')
@minLength(1)
param workspaceResourceId string

@description('Name of the separately approved diagnostic setting; do not overwrite an existing setting.')
@minLength(1)
param diagnosticSettingName string

@description('Exact provider-listed audit category group spelling from a fresh diagnosticSettingsCategories read.')
@allowed([
  'Audit'
  'audit'
])
param auditCategoryGroup string

@description('Fresh provider-listed members of the selected audit group; used to avoid duplicating RequestResponse.')
@minLength(1)
param auditGroupCategories string[]

@description('Request an additional RequestResponse route only if supported and not already in the audit group. False does not exclude group members.')
param includeRequestResponse bool = false

resource account 'Microsoft.CognitiveServices/accounts@2025-06-01' existing = {
  name: accountName
}

var auditLogs = [
  {
    categoryGroup: auditCategoryGroup
    enabled: true
  }
]

var additionalRequestResponse = includeRequestResponse && !contains(auditGroupCategories, 'RequestResponse')
  ? [
      {
        category: 'RequestResponse'
        enabled: true
      }
    ]
  : []

resource diagnostics 'Microsoft.Insights/diagnosticSettings@2021-05-01-preview' = {
  name: diagnosticSettingName
  scope: account
  properties: {
    workspaceId: workspaceResourceId
    logs: concat(auditLogs, additionalRequestResponse)
  }
}
