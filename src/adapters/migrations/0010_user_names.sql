-- 화면에서 받는 이름이나 별명. TIL 정제본의 작성자(contributors)에 쓴다.
-- 구글로 처음 로그인했거나 전에 가입한 사람은 비어 있고, 로그인한 뒤 화면이 묻는다
alter table users add column name text check (name = btrim(name) and length(name) between 2 and 20);

-- contributors는 같은 이름을 하나로 합치므로 두 사람이 한 명으로 보이지 않게 한다. 대소문자만 달라도 같다
create unique index on users (lower(name));
