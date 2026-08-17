--
-- PostgreSQL database dump
--

\restrict 3vc9bfCUqGd1kzeAWj5jbsIko7HNa0sRUjtktc68uhBYkxV1vo1ulF4wHd5dSv9

-- Dumped from database version 16.15 (Debian 16.15-1.pgdg13+2)
-- Dumped by pg_dump version 16.15 (Debian 16.15-1.pgdg13+2)

SET statement_timeout = 0;
SET lock_timeout = 0;
SET idle_in_transaction_session_timeout = 0;
SET client_encoding = 'UTF8';
SET standard_conforming_strings = on;
SELECT pg_catalog.set_config('search_path', '', false);
SET check_function_bodies = false;
SET xmloption = content;
SET client_min_messages = warning;
SET row_security = off;

--
-- Data for Name: orders; Type: TABLE DATA; Schema: public; Owner: postgres
--

INSERT INTO public.orders VALUES (1, 'widget');
INSERT INTO public.orders VALUES (2, 'gadget');
INSERT INTO public.orders VALUES (3, 'doohickey');


--
-- PostgreSQL database dump complete
--

\unrestrict 3vc9bfCUqGd1kzeAWj5jbsIko7HNa0sRUjtktc68uhBYkxV1vo1ulF4wHd5dSv9

