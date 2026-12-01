targetScope = 'resourceGroup'

@description('Existing Foundry account name from the registered environment.')
@minLength(2)
param foundryAccountName string

@description('Existing project name. Access is assigned to this project, not its account.')
@minLength(2)
param projectName string

@description('Existing shared service UAMI name from the registered environment.')
@minLength(1)
param toolsIdentityName string

@description('Current principalId from an independent ARM read of the registered service UAMI; bind and preview it before approval.')
@minLength(36)
@maxLength(36)
param toolsIdentityPrincipalId string

var roles = loadJsonContent('../roles.json')
var foundryUserRoleId = subscriptionResourceId('Microsoft.Authorization/roleDefinitions', roles.foundry_user)

resource foundryAccount 'Microsoft.CognitiveServices/accounts@2025-06-01' existing = {
  name: foundryAccountName
}

resource project 'Microsoft.CognitiveServices/accounts/projects@2026-09-01' existing = {
  parent: foundryAccount
  name: projectName
}

resource toolsIdentity 'Microsoft.ManagedIdentity/userAssignedIdentities@2023-01-31' existing = {
  name: toolsIdentityName
}

// Keep the foundation's exact-case scope/identity-resource-ID/role-GUID naming convention.
resource serviceInferenceAccess 'Microsoft.Authorization/roleAssignments@2022-04-01' = {
  name: guid(project.id, toolsIdentity.id, roles.foundry_user)
  scope: project
  properties: {
    principalId: toolsIdentityPrincipalId
    principalType: 'ServicePrincipal'
    roleDefinitionId: foundryUserRoleId
  }
}
