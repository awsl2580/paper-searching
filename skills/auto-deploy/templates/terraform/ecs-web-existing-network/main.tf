# This stack reuses an existing VPC and subnet. It intentionally does not
# declare huaweicloud_vpc or huaweicloud_vpc_subnet resources.
locals {
  network_vpc_id    = var.existing_vpc_id
  network_subnet_id = var.existing_subnet_id
}
