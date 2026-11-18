{{/*
Expand the name of the chart.
*/}}
{{- define "openmodal.name" -}}
{{- default .Chart.Name .Values.nameOverride | trunc 63 | trimSuffix "-" }}
{{- end }}

{{/*
Create a default fully qualified app name.
*/}}
{{- define "openmodal.fullname" -}}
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
{{- define "openmodal.labels" -}}
helm.sh/chart: {{ printf "%s-%s" .Chart.Name .Chart.Version | replace "+" "_" | trunc 63 | trimSuffix "-" }}
{{ include "openmodal.selectorLabels" . }}
{{- if .Chart.AppVersion }}
app.kubernetes.io/version: {{ .Chart.AppVersion | quote }}
{{- end }}
app.kubernetes.io/managed-by: {{ .Release.Service }}
{{- end }}

{{/*
Selector labels
*/}}
{{- define "openmodal.selectorLabels" -}}
app.kubernetes.io/name: {{ include "openmodal.name" . }}
app.kubernetes.io/instance: {{ .Release.Name }}
{{- end }}

{{/*
Name of the Kubernetes Secret holding OPENMODAL_API_KEY and OPENMODAL_CLUSTER_TOKEN
*/}}
{{- define "openmodal.authSecretName" -}}
{{- if .Values.auth.existingSecret -}}
{{- .Values.auth.existingSecret -}}
{{- else -}}
{{- printf "%s-auth" (include "openmodal.fullname" .) -}}
{{- end -}}
{{- end }}

{{/*
Name of the PersistentVolumeClaim for control-plane SQLite storage
*/}}
{{- define "openmodal.pvcName" -}}
{{- if .Values.controlPlane.persistence.existingClaim -}}
{{- .Values.controlPlane.persistence.existingClaim -}}
{{- else -}}
{{- printf "%s-data" (include "openmodal.fullname" .) -}}
{{- end -}}
{{- end }}

