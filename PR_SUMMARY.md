# Helmholtz Standalone Pulsar Endpoint - Infrastructure Configuration

## Summary

This PR adds configuration for a new Helmholtz standalone Pulsar endpoint to the usegalaxy-eu infrastructure playbook.

## Changes Made

### 1. RabbitMQ Configuration (`group_vars/mq.yml`)
Added new RabbitMQ user:
```yaml
- user: galaxy_helmholtz_standalone
  password: '{{ rabbitmq_password_galaxy_helmholtz_standalone }}'
  vhost: /pulsar/galaxy_helmholtz_standalone
```

### 2. Job Configuration (`templates/galaxy/config/job_conf.yml`)
Added new Pulsar runner:
```yaml
- id: pulsar_eu_helmholtz_standalone
  load: galaxy.jobs.runners.pulsar:PulsarMQJobRunner
  params:
    amqp_url: "pyamqp://galaxy_helmholtz_standalone:{{ rabbitmq_password_galaxy_helmholtz_standalone }}@mq.galaxyproject.eu:5671//pulsar/galaxy_helmholtz_standalone?ssl=1"
    galaxy_url: "https://usegalaxy.eu"
    amqp_acknowledge: "true"
    amqp_ack_republish_time: 300
    amqp_consumer_timeout: 2.0
    amqp_publish_retry: "true"
    amqp_publish_retry_max_retries: 60
```

### 3. TPV Destination (`files/galaxy/tpv/destinations.yml.j2`)
Added new destination:
```yaml
pulsar_helmholtz_standalone_tpv:
  inherits: pulsar_default
  runner: pulsar_eu_helmholtz_standalone
  max_accepted_cores: 8
  max_accepted_mem: 31
  scheduling:
    require:
      - helmholtz-standalone-pulsar
```

### 4. User Preferences (`files/galaxy/config/user_preferences_extra_conf.yml`)
Added endpoint to user-selectable destinations:
```yaml
- ["Helmholtz Standalone (Germany)", helmholtz-standalone-pulsar]
```

### 5. TPV Auto-Assignment (`files/galaxy/tpv/tool_defaults.yml.j2`)
Added automatic tag assignment for Helmholtz AAI users:
```python
# Auto-assign Helmholtz standalone Pulsar tag for users logged in via Helmholtz AAI
# This allows all Helmholtz OIDC users to access the standalone endpoint
oidc_provider = user_preferences.get("oidc_provider")
if oidc_provider == "helmholtz":
    entity.tpv_tags = entity.tpv_tags.combine(
        SchedulingTags(require=["helmholtz-standalone-pulsar"])
    )
```

This rule runs for every job and automatically assigns the `helmholtz-standalone-pulsar` scheduling tag to users who logged in via the Helmholtz AAI OIDC provider.

### 6. User Restrictions (`files/galaxy/tpv/users.yml`)
Commented out explicit user restrictions with explanation:
- Removed specific user entries (`m.bernt@ufz.de`, `conrad.ostertag@ufz.de`)
- Added comments explaining the simpler OIDC-based approach
- Kept the explicit user list commented out for future reference

## Security Model

### Approach
Following the **simpler approach**, this implementation uses:

1. **OIDC Provider-based auto-assignment** in `tool_defaults.yml.j2`:
   - All users who logged in via Helmholtz AAI automatically get the `helmholtz-standalone-pulsar` tag
   - No need to maintain a list of authorized users

2. **User preferences** to select the destination:
   - Users see "Helmholtz Standalone (Germany)" in their destination preferences
   - The destination requires the `helmholtz-standalone-pulsar` tag
   - Only Helmholtz AAI users have this tag (via the auto-assignment rule)

3. **TPV destination restrictions**:
   - The destination `pulsar_helmholtz_standalone_tpv` requires `helmholtz-standalone-pulsar` tag
   - Only users with the tag can match this destination

### How It Works

1. User logs in via Helmholtz AAI (OIDC provider: `helmholtz`)
2. Galaxy stores `oidc_provider: "helmholtz"` in user's `extra_preferences`
3. TPV's `remote_resources` rule runs for every job
4. Rule checks `user_preferences.get("oidc_provider") == "helmholtz"`
5. If true, auto-assigns `helmholtz-standalone-pulsar` scheduling tag to the job
6. Job matches `pulsar_helmholtz_standalone_tpv` destination (has the required tag)
7. Job runs on the Helmholtz standalone Pulsar endpoint

### Comparison with Explicit User Restrictions

| Aspect | Explicit Users | OIDC Provider (Simpler) |
|--------|---------------|------------------------|
| User List | Manual maintenance | Automatic based on login |
| Admin Overhead | High | Low |
| Scalability | Limited | Unlimited (all Helmholtz users) |
| Security | Strong (only listed users) | Strong (all OIDC users) |
| Flexibility | Easy to exclude users | Hard to exclude specific users |

### Why This Approach?

This approach is recommended because:
- **Simpler**: No need to maintain user lists
- **Scalable**: Works for all Helmholtz AAI users
- **Secure**: Only Helmholtz OIDC users can access it
- **Maintainable**: Single source of truth (OIDC provider)

## Comparison with UFZ EVE Pulsar

| Aspect | UFZ EVE | Helmholtz Standalone |
|--------|---------|---------------------|
| Job Manager | DRMAA + SLURM | Same (will be configured on Pulsar side) |
| Container System | CVMFS | Same (will be configured on Pulsar side) |
| User Mapping | LDAP (UFZ) | Same (will be configured on Pulsar side) |
| Security | User tags | Same (OIDC provider-based tags) |
| Resources | 56 cores / 360 GB | 8 cores / 31 GB (test limits) |
| User Authorization | Explicit users | OIDC provider (simpler) |

## Next Steps

1. **Admin Action Required**: The usegalaxy-eu admin team must add the password to `secret_group_vars/pulsar.yml`:
   ```yaml
   rabbitmq_password_galaxy_helmholtz_standalone: "YOUR_ACTUAL_PASSWORD"
   ```

2. **Pulsar Configuration**: On the Pulsar server, configure:
   - Job manager: `queued_external_drmaa` (for SLURM)
   - Container resolvers: CVMFS (for container images)
   - User mapping: LDAP lookup script

3. **Testing**: Test with Helmholtz AAI users (any user can log in via Helmholtz OIDC)

4. **Production**: Once tested, ready for all Helmholtz AAI users

## References

- PR #1769: https://github.com/usegalaxy-eu/infrastructure-playbook/pull/1769
- Documentation: https://pulsar-network.readthedocs.io/en/latest/rabbitmq.html
- TPV documentation: https://total-perspective-vortex.readthedocs.io/en/stable/
- OIDC configuration: `templates/galaxy/config/oidc_backends_config.xml`

## Testing the OIDC Provider Detection

To verify the `oidc_provider` is correctly set, you can check the user's extra_preferences in Galaxy's admin interface or via the API:

```python
# In a Galaxy Python shell or debug script
user = app.user_manager.get(user_id)
print(user.extra_preferences)
# Should contain: {'oidc_provider': 'helmholtz'} for Helmholtz AAI users
```

The `oidc_provider` is set by Galaxy's OIDC authentication system based on which provider was used to log in.
