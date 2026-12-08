"""threads: root_message_id foreign key on Postgres (synapse#36)

The initial schema declares threads.root_message_id -> messages.id with
use_alter=True, because threads and messages reference each other. SQLite
can't add a constraint with ALTER, so SQLAlchemy writes it inside CREATE TABLE
there, and SQLite databases already have it. On Postgres it is left for an
ALTER that the initial migration never ran, so the constraint was missing and
`alembic check` reported it. This adds it wherever it's absent, and leaves a
database that has it alone.

Revision ID: 5fa515dbdf82
Revises: 6dd09834b6f2
Create Date: 2026-12-08 15:20:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = '5fa515dbdf82'
down_revision: Union[str, Sequence[str], None] = '6dd09834b6f2'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

FK_NAME = 'fk_threads_root_message_id_messages'


def _existing_fk_names() -> list[str | None]:
    """Names of every threads.root_message_id -> messages foreign key, whatever it's called."""
    inspector = sa.inspect(op.get_bind())
    return [
        fk.get('name')
        for fk in inspector.get_foreign_keys('threads')
        if fk.get('constrained_columns') == ['root_message_id']
        and fk.get('referred_table') == 'messages'
    ]


def upgrade() -> None:
    """Upgrade schema."""
    if op.get_bind().dialect.name == 'sqlite' or _existing_fk_names():
        return
    op.create_foreign_key(FK_NAME, 'threads', 'messages', ['root_message_id'], ['id'])


def downgrade() -> None:
    """Downgrade schema."""
    # SQLite's constraint came from CREATE TABLE and goes with the table.
    if op.get_bind().dialect.name == 'sqlite':
        return
    # Drop it by the name it actually has, which may not be FK_NAME.
    for name in _existing_fk_names():
        if name:
            op.drop_constraint(name, 'threads', type_='foreignkey')
