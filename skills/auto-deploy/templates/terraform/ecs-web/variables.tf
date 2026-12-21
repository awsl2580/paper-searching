variable "region" {
  type = string
}

variable "security_token" {
  type      = string
  sensitive = true
  default   = ""
}

variable "availability_zone" {
  type = string
}

variable "app_name" {
  type = string
}

variable "vpc_name" {
  type = string
}

variable "vpc_cidr" {
  type = string
}

variable "subnet_name" {
  type = string
}

variable "subnet_cidr" {
  type = string
}

variable "subnet_gateway_ip" {
  type = string
}

variable "security_group_name" {
  type = string
}

variable "instance_name" {
  type = string
}

variable "instance_flavor_name" {
  type = string
}

variable "instance_image_name" {
  type        = string
  description = "Supports regular expression matching."
}

variable "system_disk_type" {
  type = string
}

variable "system_disk_size" {
  type = number
}

variable "keypair_name" {
  type = string
}

variable "keypair_public_key" {
  type      = string
  sensitive = true
}

variable "eip_type" {
  type = string
}

variable "bandwidth_name" {
  type = string
}

variable "bandwidth_size" {
  type = number
}

variable "bandwidth_share_type" {
  type = string
}

variable "bandwidth_charge_mode" {
  type = string
}

variable "ssh_cidr" {
  type = string
}

variable "app_port" {
  type = number
}

variable "app_public_cidr" {
  type    = string
  default = "0.0.0.0/0"
}

variable "open_http" {
  type    = bool
  default = true
}

variable "open_https" {
  type    = bool
  default = true
}
variable "create_rds" {
  type    = bool
  default = false
}

variable "rds_name" {
  type    = string
  default = ""
}

variable "rds_engine" {
  type    = string
  default = "MySQL"
}

variable "rds_version" {
  type    = string
  default = "8.0"
}

variable "rds_flavor" {
  type    = string
  default = "rds.mysql.n1.large.2"
}

variable "rds_storage_gb" {
  type    = number
  default = 40
}

variable "rds_db_name" {
  type    = string
  default = "app"
}

variable "rds_password" {
  type      = string
  sensitive = true
  default   = ""
}

variable "create_redis" {
  type    = bool
  default = false
}

variable "redis_name" {
  type    = string
  default = ""
}

variable "redis_version" {
  type    = string
  default = "5.0"
}

variable "redis_flavor" {
  type    = string
  default = "redis.single.xu1.large.1"
}

variable "redis_capacity_gb" {
  type    = number
  default = 1
}

variable "redis_password" {
  type      = string
  sensitive = true
  default   = ""
}
