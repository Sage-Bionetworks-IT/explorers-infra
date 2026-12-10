"""A config that passes every check, shared by the loader and planner tests."""

VALID_CONFIG = {
    "AWS_ROLE_ARN": "arn:aws:iam::123456789012:role/example",
    "VPC_CIDR": "10.0.0.0/24",
    "FQDN": "dev.example.org",
    "CERTIFICATE_ID": "01234567-89ab-cdef-0123-456789abcdef",
    "TAGS": {"CostCenter": "Example / 000000", "Environment": "dev"},
    "AUTO_SCALE_CAPACITY": {"MIN": 1, "MAX": 2},
    "GTM_CONTAINER_ID": "",
    "APP_VERSION": "edge",
}
