output "instance_id" {
  value = huaweicloud_compute_instance.app.id
}

output "public_ip" {
  value = huaweicloud_vpc_eip.app.address
}

output "private_ip" {
  value = try(huaweicloud_compute_instance.app.network[0].fixed_ip_v4, null)
}

output "security_group_id" {
  value = huaweicloud_networking_secgroup.app.id
}

output "vpc_id" {
  value = huaweicloud_vpc.app.id
}

output "subnet_id" {
  value = huaweicloud_vpc_subnet.app.id
}
output "rds_private_ip" {
  value = var.create_rds ? try(huaweicloud_rds_instance.app[0].private_ips[0], null) : null
}

output "rds_port" {
  value = var.create_rds ? local.rds_port : null
}

output "rds_engine" {
  value = var.create_rds ? var.rds_engine : null
}

output "rds_db_name" {
  value = var.create_rds ? var.rds_db_name : null
}

output "redis_private_ip" {
  value = var.create_redis ? try(huaweicloud_dcs_instance.app[0].ip, null) : null
}

output "redis_port" {
  value = var.create_redis ? local.redis_port : null
}
