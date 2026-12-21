locals {
  rds_port   = var.rds_engine == "PostgreSQL" ? 5432 : 3306
  redis_port = 6379

  create_data_services = var.create_rds || var.create_redis

  data_service_ports = concat(
    var.create_rds ? [local.rds_port] : [],
    var.create_redis ? [local.redis_port] : [],
  )
}

resource "huaweicloud_networking_secgroup" "data" {
  count       = local.create_data_services ? 1 : 0
  name        = "${var.security_group_name}-data"
  description = "auto-deploy data services for ${var.app_name}"
}

resource "huaweicloud_networking_secgroup_rule" "data_ingress" {
  for_each          = toset([for p in local.data_service_ports : tostring(p)])
  security_group_id = huaweicloud_networking_secgroup.data[0].id
  direction         = "ingress"
  ethertype         = "IPv4"
  protocol          = "tcp"
  port_range_min    = tonumber(each.value)
  port_range_max    = tonumber(each.value)
  remote_group_id   = huaweicloud_networking_secgroup.app.id
}

resource "huaweicloud_rds_instance" "app" {
  count = var.create_rds ? 1 : 0

  name              = var.rds_name != "" ? var.rds_name : "auto-deploy-rds-${var.app_name}"
  flavor            = var.rds_flavor
  vpc_id            = local.network_vpc_id
  subnet_id         = local.network_subnet_id
  security_group_id = huaweicloud_networking_secgroup.data[0].id
  availability_zone = [var.availability_zone]

  db {
    type     = var.rds_engine
    version  = var.rds_version
    password = var.rds_password
  }

  volume {
    type = "CLOUDSSD"
    size = var.rds_storage_gb
  }

  backup_strategy {
    start_time = "19:00-20:00"
    keep_days  = 7
  }
}

resource "huaweicloud_dcs_instance" "app" {
  count = var.create_redis ? 1 : 0

  name               = var.redis_name != "" ? var.redis_name : "auto-deploy-redis-${var.app_name}"
  engine             = "Redis"
  engine_version     = var.redis_version
  capacity           = var.redis_capacity_gb
  flavor             = var.redis_flavor
  vpc_id             = local.network_vpc_id
  subnet_id          = local.network_subnet_id
  security_group_id  = huaweicloud_networking_secgroup.data[0].id
  password           = var.redis_password
  availability_zones = [var.availability_zone]
}