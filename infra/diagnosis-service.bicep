targetScope = 'resourceGroup'

@description('Optional separate cache service, not used by the baseline MCP diagnosis topology.')
@minLength(1)
@maxLength(24)
param environmentName string

param toolsEnvironmentName string
param registryName string
param storageAccountName string

@allowed(['westus3'])
param location string = 'westus3'

@description('Actual tenant GUID. No synthetic identifier may be deployed.')
@minLength(36)
@maxLength(36)
param tenantId string

@description('Actual single-tenant API application client GUID, not its service principal object ID.')
@minLength(36)
@maxLength(36)
param apiAppClientId string

@description('Actual hosted instance principal object GUID, never the persistence/tools UAMI.')
@minLength(36)
@maxLength(36)
param allowedCallerPrincipalId string

@description('Actual hosted instance client GUID; checked against the v2 azp claim.')
@minLength(36)
@maxLength(36)
param allowedCallerClientId string

@description('Separately approved, built and verified diagnosis service image in the existing ACR, pinned by SHA256 digest.')
@minLength(80)
param serviceImage string

var tags = {
  demo: 'contoso-field-agent'
  'azd-env-name': environmentName
}
var tableRoleId = subscriptionResourceId('Microsoft.Authorization/roleDefinitions', '0a9a7e1f-b9d0-4cc4-a60d-0319b160aaa3')
var acrRoleId = subscriptionResourceId('Microsoft.Authorization/roleDefinitions', '7f951dda-4ed3-4680-a7ca-43fe172d538d')

resource toolsEnvironment 'Microsoft.App/managedEnvironments@2025-01-01' existing = {
  name: toolsEnvironmentName
}
resource registry 'Microsoft.ContainerRegistry/registries@2025-11-01' existing = {
  name: registryName
}
resource storage 'Microsoft.Storage/storageAccounts@2025-01-01' existing = {
  name: storageAccountName
}
resource tableService 'Microsoft.Storage/storageAccounts/tableServices@2025-01-01' existing = {
  parent: storage
  name: 'default'
}
resource idempotency 'Microsoft.Storage/storageAccounts/tableServices/tables@2025-01-01' existing = {
  parent: tableService
  name: 'idempotency'
}

resource serviceIdentity 'Microsoft.ManagedIdentity/userAssignedIdentities@2023-01-31' = {
  name: 'id-cfa-diagnosis'
  location: location
  tags: tags
}

// Names use static resource IDs, not the unresolved new principal ID.
resource tableContributor 'Microsoft.Authorization/roleAssignments@2022-04-01' = {
  name: guid(idempotency.id, serviceIdentity.id, tableRoleId)
  scope: idempotency
  properties: {
    principalId: serviceIdentity.properties.principalId
    principalType: 'ServicePrincipal'
    roleDefinitionId: tableRoleId
  }
}
resource registryPull 'Microsoft.Authorization/roleAssignments@2022-04-01' = {
  name: guid(registry.id, serviceIdentity.id, acrRoleId)
  scope: registry
  properties: {
    principalId: serviceIdentity.properties.principalId
    principalType: 'ServicePrincipal'
    roleDefinitionId: acrRoleId
  }
}

resource app 'Microsoft.App/containerApps@2025-01-01' = {
  name: 'ca-cfa-diagnosis'
  location: location
  tags: tags
  identity: {
    type: 'UserAssigned'
    userAssignedIdentities: {
      '${serviceIdentity.id}': {}
    }
  }
  properties: {
    environmentId: toolsEnvironment.id
    workloadProfileName: 'Consumption'
    configuration: {
      activeRevisionsMode: 'Single'
      ingress: {
        // Public promotion is a separate approved app-only change after live auth verification.
        external: false
        targetPort: 8080
        transport: 'auto'
        allowInsecure: false
      }
      registries: [
        {
          server: registry.properties.loginServer
          identity: serviceIdentity.id
        }
      ]
    }
    template: {
      containers: [
        {
          name: 'diagnosis-cache'
          image: serviceImage
          resources: {
            cpu: json('0.5')
            memory: '1Gi'
          }
          env: [
            {
              name: 'DIAGNOSIS_CACHE_TENANT_ID'
              value: tenantId
            }
            {
              name: 'DIAGNOSIS_CACHE_API_CLIENT_ID'
              value: apiAppClientId
            }
            {
              name: 'DIAGNOSIS_CACHE_ALLOWED_PRINCIPAL_ID'
              value: allowedCallerPrincipalId
            }
            {
              name: 'DIAGNOSIS_CACHE_ALLOWED_CALLER_CLIENT_ID'
              value: allowedCallerClientId
            }
            {
              name: 'SERVICEUAMI_CLIENT_ID'
              value: serviceIdentity.properties.clientId
            }
            {
              name: 'STORAGE_TABLE_ENDPOINT'
              value: 'https://${storageAccountName}.table.${environment().suffixes.storage}/'
            }
            {
              name: 'STORAGE_TABLE_NAME'
              value: 'idempotency'
            }
          ]
          probes: [
            {
              type: 'Startup'
              tcpSocket: {
                port: 8080
              }
              initialDelaySeconds: 1
              periodSeconds: 5
              timeoutSeconds: 2
              failureThreshold: 30
            }
            {
              type: 'Readiness'
              tcpSocket: {
                port: 8080
              }
              periodSeconds: 5
              timeoutSeconds: 2
              failureThreshold: 3
            }
            {
              type: 'Liveness'
              tcpSocket: {
                port: 8080
              }
              periodSeconds: 10
              timeoutSeconds: 2
              failureThreshold: 3
            }
          ]
        }
      ]
      scale: {
        minReplicas: 1
        maxReplicas: 1
      }
    }
  }
  dependsOn: [
    tableContributor
    registryPull
  ]
}

resource authentication 'Microsoft.App/containerApps/authConfigs@2025-01-01' = {
  parent: app
  name: 'current'
  properties: {
    platform: {
      enabled: true
    }
    globalValidation: {
      unauthenticatedClientAction: 'Return401'
      excludedPaths: []
    }
    httpSettings: {
      requireHttps: true
    }
    identityProviders: {
      azureActiveDirectory: {
        enabled: true
        registration: {
          clientId: apiAppClientId
          openIdIssuer: '${environment().authentication.loginEndpoint}${tenantId}/v2.0'
        }
        validation: {
          allowedAudiences: [
            apiAppClientId
          ]
          defaultAuthorizationPolicy: {
            allowedApplications: [
              allowedCallerClientId
            ]
            allowedPrincipals: {
              identities: [
                allowedCallerPrincipalId
              ]
            }
          }
        }
      }
    }
    login: {
      tokenStore: {
        enabled: false
      }
    }
  }
}

output DIAGNOSIS_SERVICE_RESOURCE_ID string = app.id
output DIAGNOSIS_SERVICE_IDENTITY_ID string = serviceIdentity.id
output DIAGNOSIS_SERVICE_IDENTITY_PRINCIPAL_ID string = serviceIdentity.properties.principalId
output DIAGNOSIS_SERVICE_IDENTITY_CLIENT_ID string = serviceIdentity.properties.clientId
output DIAGNOSIS_CACHE_API_CLIENT_ID string = apiAppClientId
output DIAGNOSIS_SERVICE_AUTH_CONFIG_ID string = authentication.id
output DIAGNOSIS_SERVICE_INITIAL_INGRESS string = 'internal'
