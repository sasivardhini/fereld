-- Private document store with stored embeddings and per-group access.
-- Fereld restores the database with --no-owner --no-privileges, so this app does
-- not depend on custom roles or grants: PostgREST exposes only the api schema,
-- and every api function enforces the caller's identity from the signed JWT.
create schema app;
create schema api;

create table app.members (
  username text not null,
  group_name text not null,
  primary key (username, group_name)
);

create table app.documents (
  id bigint generated always as identity primary key,
  title text not null,
  citation text not null,
  group_name text not null,
  body text not null,
  file_path text not null,
  file_sha256 text not null,
  embedding float8[] not null,
  embedding_model text not null
);

create table app.notes (
  id bigint generated always as identity primary key,
  document_id bigint not null references app.documents(id),
  author text not null,
  body text not null,
  created_at timestamptz not null default now()
);

create function app.caller() returns text language plpgsql stable as $$
declare
  who text := nullif(current_setting('request.jwt.claims', true), '')::json ->> 'sub';
begin
  if who is null then
    raise insufficient_privilege using message = 'authentication required';
  end if;
  return who;
end $$;

create function app.can_read(who text, doc_id bigint) returns boolean language sql stable as $$
  select exists (
    select 1 from app.documents d join app.members m on m.group_name = d.group_name
    where d.id = doc_id and m.username = who)
$$;

create function app.cosine(a float8[], b float8[]) returns float8 language sql immutable as $$
  select sum(x * y) / nullif(sqrt(sum(x * x)) * sqrt(sum(y * y)), 0)
  from unnest(a, b) as t(x, y)
$$;

-- Returns the caller's best-matching readable documents. Documents the caller
-- cannot read are never ranked or returned.
create function api.search(query_embedding float8[], k int default 3)
returns table (document_id bigint, title text, citation text, body text, score float8,
               id text, revision text, section text, principal json)
language plpgsql stable as $$
declare
  who text := app.caller();
begin
  return query
    select d.id, d.title, d.citation, d.body, app.cosine(d.embedding, query_embedding),
           d.file_path, d.file_sha256, d.citation,
           json_build_object('id', who, 'role', d.group_name, 'tenant', 'warehouse')
    from app.documents d
    where app.can_read(who, d.id)
    order by 5 desc
    limit k;
end $$;

create function api.add_note(document_id bigint, body text) returns bigint
language plpgsql volatile as $$
declare
  who text := app.caller();
  new_id bigint;
begin
  if not app.can_read(who, document_id) then
    raise insufficient_privilege using message = 'no access to this document';
  end if;
  insert into app.notes (document_id, author, body) values (document_id, who, body)
  returning id into new_id;
  return new_id;
end $$;

create function api.inventory() returns json language sql stable as $$
  select json_build_object(
    'documents', (select count(*) from app.documents),
    'embedded', (select count(*) from app.documents where cardinality(embedding) > 0),
    'embedding_models', (select json_agg(distinct embedding_model) from app.documents),
    'file_sha256', (select json_object_agg(file_path, file_sha256) from app.documents))
  where app.caller() is not null
$$;
