{{/*
Expand the name of the chart.
*/}}
{{- define "fereld.name" -}}
{{- default .Chart.Name .Values.nameOverride | trunc 63 | trimSuffix "-" }}
{{- end }}

{{/*
Create a default fully qualified app name.
*/}}
{{- define "fereld.fullname" -}}
{{- if .Values.fullnameOverride }}
{{- .Values.fullnameOverride | trunc 63 | trimSuffix "-" }}
{{- else }}
{{- $name := default .Chart.Name .Values.nameOverride }}
{{- if contains $name .Release.Name }}
{{- .Release.Name | trunc 63 | trimSuffix "-" }}
{{- else }}
{{- printf "%s-%s" .Release.Name $name | trunc 63 | trimSuffix "-" }}
{{- end }}
{{- end }}
{{- end }}

{{/*
Common labels
*/}}
{{- define "fereld.labels" -}}
helm.sh/chart: {{ printf "%s-%s" .Chart.Name .Chart.Version | replace "+" "_" | trunc 63 | trimSuffix "-" }}
{{ include "fereld.selectorLabels" . }}
{{- if .Chart.AppVersion }}
app.kubernetes.io/version: {{ .Chart.AppVersion | quote }}
{{- end }}
app.kubernetes.io/managed-by: {{ .Release.Service }}
{{- end }}

{{/*
Selector labels
*/}}
{{- define "fereld.selectorLabels" -}}
app.kubernetes.io/name: {{ include "fereld.name" . }}
app.kubernetes.io/instance: {{ .Release.Name }}
{{- end }}

{{/*
Name of the Kubernetes Secret holding FERELD_API_KEY and FERELD_CLUSTER_TOKEN
*/}}
{{- define "fereld.authSecretName" -}}
{{- if .Values.auth.existingSecret -}}
{{- .Values.auth.existingSecret -}}
{{- else -}}
{{- printf "%s-auth" (include "fereld.fullname" .) -}}
{{- end -}}
{{- end }}

{{/*
Name of the PersistentVolumeClaim for control-plane SQLite storage
*/}}
{{- define "fereld.pvcName" -}}
{{- if .Values.controlPlane.persistence.existingClaim -}}
{{- .Values.controlPlane.persistence.existingClaim -}}
{{- else -}}
{{- printf "%s-data" (include "fereld.fullname" .) -}}
{{- end -}}
{{- end }}

