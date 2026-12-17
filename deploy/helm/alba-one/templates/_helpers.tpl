{{/* Common labels. Service names are fixed (alba-one-api etc.) because the
     web FASTAPI_INTERNAL_URL, MCP DNS env and NetworkPolicies depend on them;
     fullnameOverride therefore only affects chart-level naming, not services. */}}
{{- define "alba-one.labels" -}}
app.kubernetes.io/part-of: alba-one
app.kubernetes.io/managed-by: {{ .Release.Service }}
helm.sh/chart: {{ printf "%s-%s" .Chart.Name .Chart.Version }}
{{- end }}
{{- define "alba-one.image" -}}
{{- printf "%s/%s:%s" .root.Values.global.imageRegistry .repository .tag -}}
{{- end }}
{{- define "alba-one.podSecurity" -}}
securityContext:
  {{- toYaml .Values.podSecurityContext | nindent 2 }}
{{- if .Values.global.imagePullSecrets }}
imagePullSecrets:
  {{- toYaml .Values.global.imagePullSecrets | nindent 2 }}
{{- end }}
{{- end }}
