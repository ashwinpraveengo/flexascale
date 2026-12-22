{{- define "flexascale.labels" -}}
app.kubernetes.io/name: flexascale
app.kubernetes.io/instance: {{ .Release.Name }}
app.kubernetes.io/version: {{ .Chart.AppVersion | quote }}
app.kubernetes.io/managed-by: {{ .Release.Service }}
helm.sh/chart: {{ .Chart.Name }}-{{ .Chart.Version }}
{{- end -}}

{{- define "flexascale.validate" -}}
{{- if not (has .Values.policy.mode (list "observe" "live")) -}}
{{- fail (printf "policy.mode must be 'observe' or 'live', got '%s'" .Values.policy.mode) -}}
{{- end -}}
{{- if not .Values.policy.name -}}
{{- fail "policy.name (the application's name, a DNS label) is required" -}}
{{- end -}}
{{- if not .Values.policy.prometheus_url -}}
{{- fail "policy.prometheus_url is required" -}}
{{- end -}}
{{- if and .Values.operator.auto (ne .Values.policy.mode "live") -}}
{{- fail "operator.auto=true needs policy.mode=live (in observe mode nothing is owned by anyone but the HPA)" -}}
{{- end -}}
{{- if not (has .Values.recovery.antiAffinity (list "required" "preferred")) -}}
{{- fail "recovery.antiAffinity must be 'required' or 'preferred'" -}}
{{- end -}}
{{- if not .Values.policy.namespace -}}
{{- fail "policy.namespace (the target application namespace) is required" -}}
{{- end -}}
{{- if lt (int .Values.policy.max_replicas) (int .Values.policy.min_replicas) -}}
{{- fail "policy.max_replicas must be >= policy.min_replicas" -}}
{{- end -}}
{{- end -}}

{{- define "flexascale.image" -}}
{{- $r := .root.Values.image.registry -}}
{{- if $r }}{{ trimSuffix "/" $r }}/{{ end }}{{ .img.repository }}:{{ .img.tag | default .root.Chart.AppVersion }}
{{- end -}}

{{- define "flexascale.podSecurity" -}}
runAsNonRoot: true
runAsUser: 65534
seccompProfile: {type: RuntimeDefault}
{{- end -}}

{{- define "flexascale.containerSecurity" -}}
allowPrivilegeEscalation: false
readOnlyRootFilesystem: true
capabilities: {drop: ["ALL"]}
{{- end -}}
