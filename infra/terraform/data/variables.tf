# To change a value, change its default here in a PR, then a person applies the layer
# (docs/how-to/deploy-aws-infrastructure.md §9). The release PR's plan passes no values, so one
# set in a local .tfvars would show there as a difference that never goes away.

variable "onprem_import_alarm_enabled" {
  type        = bool
  default     = false
  description = "Create the alarm for a stalled on-prem import; only once its metric has data, or it fires at once"
}

variable "onprem_backup_alarm_enabled" {
  type        = bool
  default     = false
  description = "Create the alarm for a stalled on-prem backup; only once its metric has data, or it fires at once"
}
