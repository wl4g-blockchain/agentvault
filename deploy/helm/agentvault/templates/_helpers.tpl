{{- define "agentvault.name" -}}
{{- default "agentvault" .Values.agentvault.backend.nameOverride | trunc 63 | trimSuffix "-" -}}
{{- end -}}

{{- define "agentvault.fullname" -}}
{{- if .Values.agentvault.backend.fullnameOverride -}}
{{- .Values.agentvault.backend.fullnameOverride | trunc 63 | trimSuffix "-" -}}
{{- else -}}
{{- printf "%s-%s" .Release.Name (include "agentvault.name" .) | trunc 63 | trimSuffix "-" -}}
{{- end -}}
{{- end -}}

{{- define "agentvault.labels" -}}
helm.sh/chart: {{ printf "%s-%s" .Chart.Name .Chart.Version | replace "+" "_" }}
app.kubernetes.io/name: {{ include "agentvault.name" . }}
app.kubernetes.io/instance: {{ .Release.Name }}
app.kubernetes.io/version: {{ .Chart.AppVersion | quote }}
app.kubernetes.io/managed-by: {{ .Release.Service }}
{{- end -}}

{{- define "agentvault.selectorLabels" -}}
app.kubernetes.io/name: {{ include "agentvault.name" . }}
app.kubernetes.io/instance: {{ .Release.Name }}
{{- end -}}

{{- define "agentvault.serviceAccountName" -}}
{{- default (include "agentvault.fullname" .) .Values.agentvault.backend.serviceAccount.name -}}
{{- end -}}

{{- define "agentvault.authguardEnabled" -}}
{{- if index .Values "authguard-middleware" "integration" "enabled" }}true{{ else }}false{{ end -}}
{{- end -}}

{{- define "agentvault.certs.secretName" -}}
{{- $settings := index .root.Values.agentvault .component -}}
{{- $name := include "agentvault.fullname" .root -}}
{{- if eq .component "frontend" -}}{{- $name = printf "%s-web" $name -}}{{- end -}}
{{- default (printf "%s-tls" $name) $settings.certs.secretName -}}
{{- end -}}

{{- define "agentvault.certs.backendEnv" -}}
{{- if .Values.agentvault.backend.certs.enabled -}}
{{- $secret := include "agentvault.certs.secretName" (dict "root" . "component" "backend") -}}
{{- range $field, $key := dict "AGENTVAULT__SERVER__TLS__CERTIFICATE" "tls.crt" "AGENTVAULT__SERVER__TLS__PRIVATE_KEY" "tls.key" "AGENTVAULT__SERVER__AUTHGUARD__SCOPE_RESOLVER__CA_CERTIFICATE" "ca.crt" }}
- name: {{ $field }}
  valueFrom:
    secretKeyRef: { name: {{ $secret }}, key: {{ $key }} }
{{- end }}
{{- end -}}
{{- end -}}


{{- define "agentvault.secretsProvider" -}}
{{- lower (default "kubernetes" .Values.agentvault.backend.secrets.provider) -}}
{{- end -}}

{{- define "agentvault.csiSecretsMountPath" -}}
/etc/agentvault/secrets
{{- end -}}

{{- define "agentvault.vaultAnnotations" -}}
vault.hashicorp.com/agent-inject: "true"
vault.hashicorp.com/role: {{ required "agentvault.backend.secrets.vault.vaultRole is required when secrets.provider=vault" .Values.agentvault.backend.secrets.vault.vaultRole | quote }}
vault.hashicorp.com/agent-init-first: "true"
vault.hashicorp.com/agent-inject-secret-env: {{ required "agentvault.backend.secrets.vault.secretPath is required when secrets.provider=vault" .Values.agentvault.backend.secrets.vault.secretPath | quote }}
vault.hashicorp.com/agent-inject-template-env: |
  {{ print "{{" }}- with secret {{ .Values.agentvault.backend.secrets.vault.secretPath | quote }} -{{ print "}}" }}
  {{ print "{{" }} .Data.data.env {{ print "}}" }}
  {{ print "{{" }}- end -{{ print "}}" }}
{{- end -}}
