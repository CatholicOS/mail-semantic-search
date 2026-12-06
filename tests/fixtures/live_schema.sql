-- Schema of the live mail_semantic database on the reference server, 2026-12-06
-- (pg_dump --schema-only --no-owner --no-privileges, PostgreSQL 18.7, pgvector 0.8.7).
-- tests/test_migrations.py checks that the migrations reproduce it.
--
-- PostgreSQL database dump
--


-- Dumped from database version 18.7 (Ubuntu 18.7-1.pgdg24.04+5)
-- Dumped by pg_dump version 18.7 (Ubuntu 18.7-1.pgdg24.04+5)

SET statement_timeout = 0;
SET lock_timeout = 0;
SET idle_in_transaction_session_timeout = 0;
SET transaction_timeout = 0;
SET client_encoding = 'UTF8';
SET standard_conforming_strings = on;
SELECT pg_catalog.set_config('search_path', '', false);
SET check_function_bodies = false;
SET xmloption = content;
SET client_min_messages = warning;
SET row_security = off;

--
-- Name: vector; Type: EXTENSION; Schema: -; Owner: -
--

CREATE EXTENSION IF NOT EXISTS vector WITH SCHEMA public;


--
-- Name: EXTENSION vector; Type: COMMENT; Schema: -; Owner: -
--

COMMENT ON EXTENSION vector IS 'vector data type and ivfflat and hnsw access methods';


SET default_tablespace = '';

SET default_table_access_method = heap;

--
-- Name: email_embeddings; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.email_embeddings (
    content_hash bytea NOT NULL,
    chunk_index smallint NOT NULL,
    source_kind smallint DEFAULT 0 NOT NULL,
    embedding public.vector(768) NOT NULL
);


--
-- Name: indexed_hashes; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.indexed_hashes (
    content_hash bytea NOT NULL,
    chunk_count smallint NOT NULL,
    indexed_at timestamp with time zone DEFAULT now() NOT NULL
);


--
-- Name: mailbox_items; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.mailbox_items (
    mailbox text NOT NULL,
    folder text NOT NULL,
    uidvalidity bigint NOT NULL,
    uid bigint NOT NULL,
    maildir_base text NOT NULL,
    content_hash bytea NOT NULL,
    msg_date timestamp with time zone,
    has_attachment boolean DEFAULT false NOT NULL
);


--
-- Name: email_embeddings email_embeddings_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.email_embeddings
    ADD CONSTRAINT email_embeddings_pkey PRIMARY KEY (content_hash, chunk_index);


--
-- Name: indexed_hashes indexed_hashes_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.indexed_hashes
    ADD CONSTRAINT indexed_hashes_pkey PRIMARY KEY (content_hash);


--
-- Name: mailbox_items mailbox_items_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.mailbox_items
    ADD CONSTRAINT mailbox_items_pkey PRIMARY KEY (mailbox, folder, uidvalidity, uid);


--
-- Name: idx_email_embeddings_hnsw; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX idx_email_embeddings_hnsw ON public.email_embeddings USING hnsw (embedding public.vector_cosine_ops) WITH (m='16', ef_construction='64');


--
-- Name: idx_mailbox_items_content_hash; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX idx_mailbox_items_content_hash ON public.mailbox_items USING btree (content_hash);


--
-- Name: idx_mailbox_items_mailbox_date; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX idx_mailbox_items_mailbox_date ON public.mailbox_items USING btree (mailbox, msg_date DESC);


--
-- Name: idx_mailbox_items_mailbox_folder; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX idx_mailbox_items_mailbox_folder ON public.mailbox_items USING btree (mailbox, folder);


--
-- Name: email_embeddings email_embeddings_content_hash_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.email_embeddings
    ADD CONSTRAINT email_embeddings_content_hash_fkey FOREIGN KEY (content_hash) REFERENCES public.indexed_hashes(content_hash) ON DELETE CASCADE;


--
-- Name: mailbox_items mailbox_items_content_hash_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.mailbox_items
    ADD CONSTRAINT mailbox_items_content_hash_fkey FOREIGN KEY (content_hash) REFERENCES public.indexed_hashes(content_hash);


--
-- PostgreSQL database dump complete
--


