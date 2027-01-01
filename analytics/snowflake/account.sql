-- Paste this into a worksheet of a new Snowflake account and run all of it once. It makes a small
-- warehouse that sleeps after a minute, a limit of 20 credits, an empty database, and a user that
-- only this repository's workflow on GitHub can sign in as. There is no password.
use role accountadmin;

create warehouse if not exists taxi
    warehouse_size = xsmall auto_suspend = 60 auto_resume = true initially_suspended = true;
create resource monitor if not exists taxi_limit
    with credit_quota = 20 triggers on 100 percent do suspend_immediate;
alter warehouse taxi set resource_monitor = taxi_limit;

create database if not exists taxi;
create role if not exists taxi_builder;
grant usage, operate, monitor on warehouse taxi to role taxi_builder;
grant usage, create schema on database taxi to role taxi_builder;
grant role taxi_builder to role accountadmin;

-- GitHub signs a token that says which repository and branch is running. The numbers are the fixed
-- ids of the owner and the repository, so nobody can take the name over.
create user if not exists taxi_builder
    type = service default_role = taxi_builder default_warehouse = taxi
    workload_identity = (
        type = oidc
        issuer = 'https://token.actions.githubusercontent.com'
        subject = 'repo:ananyat6979-commits@226779256/Data-Integrity-Compiler@1434171163:ref:refs/heads/main'
    );
grant role taxi_builder to user taxi_builder;

-- Save this value in the repository on GitHub: Settings, Secrets and variables, Actions, Variables,
-- New repository variable, with the name SNOWFLAKE_ACCOUNT.
select current_organization_name() || '-' || current_account_name() as snowflake_account;
