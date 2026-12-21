# Resource definitions are split by resource type in this template directory.
locals {
  network_vpc_id    = huaweicloud_vpc.app.id
  network_subnet_id = huaweicloud_vpc_subnet.app.id
}
