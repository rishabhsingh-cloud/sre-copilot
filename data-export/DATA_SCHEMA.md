# Reveal Map — data schema

File: `reveal-map-data.json` (live data, 9 platforms · 92 services · 393 flows).
Everything is real: health/alarms from CloudWatch, instances from EC2, connections from VPC Flow Logs.

## Shape

```jsonc
{
  "meta": {
    "grouping_levels": ["environment", "platform", "role", "service"],
    "health_values": ["ok", "warn", "crit", "idle"],
    "counts": { "platforms": 9, "services": 92, "flows": 393 }
  },

  "platforms": [                       // top-level groups (bubbles)
    {
      "name": "ARAP & PostgreSQL",
      "worst_health": "warn",          // worst health among its services -> color the group
      "service_count": 8,
      "services": [                    // leaves
        {
          "name": "ARAP-PSQL-Master-Prod",   // unique display name; flows reference this
          "health": "ok",                    // ok | warn | crit | idle  -> node color
          "environment": "prod",             // prod | qa | preprod | dev | sandbox | unlabeled
          "role": "database",                // app | database | worker | messaging | observability | infra/edge | other
          "availability_zone": "ap-south-1b",
          "instance_type": "c6a.4xlarge",
          "vcpu": 16,
          "traffic_bytes": 2879448226,       // size option: traffic
          "connections": 86553,
          "alarms_firing": 0                 // size option: alarms
        }
      ]
    }
  ],

  "flows": [                           // real service-to-service connections (the lines)
    {
      "from": "ApiRouter-1-Prod",      // matches a service `name`
      "to":   "ARAP-PSQL-Master-Prod",
      "connections": 38517,            // line thickness option
      "bytes": 949878885,              // line thickness option
      "port":  "5432/tcp"              // the service port (5432=Postgres, 27017=Mongo, 9200=ES, 9093=Kafka)
    }
  ]
}
```

## How to use it

- **Grouping / nesting**: default nesting is `platform → service`. Every service also carries
  `environment` and `role`, so you can nest deeper (e.g. `environment → platform → role → service`)
  or regroup entirely — no data changes needed.
- **Node color** = `health` (green `ok`, amber `warn`, red `crit`, grey `idle`). Group color = `worst_health`.
- **Node size** = pick any of `traffic_bytes`, `connections`, `vcpu`, `alarms_firing`, or a fixed size.
- **Lines** = `flows`; `from`/`to` are service `name`s. Thickness from `connections` or `bytes`.
- **Direction**: `from → to` is the client → server direction (server side is the lower port).

## Refreshing

Re-run `python export_for_design.py` (from the venv) to regenerate with current health + traffic.
