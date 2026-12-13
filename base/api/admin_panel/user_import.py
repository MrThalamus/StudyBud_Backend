import codecs
import csv
import io
from dataclasses import dataclass
from openpyxl import load_workbook
from zipfile import BadZipFile
from openpyxl.utils.exceptions import InvalidFileException

ALLOWED_EXTENSIONS = ('.txt', '.xlsx') 
MAX_FILE_SIZE = 1 * 1024 * 1024
MAX_ROWS = 500
REQUIRED_COLUMNS = ('email', 'username', 'name', 'password')
OPTIONAL_COLUMNS = ('bio',)
DELIMITER = ','                 

NOT_STRIPPED = ('password',)               
class ImportFileError(Exception):
  """The file as a whole can't be used. The message is safe to show to the admin."""


@dataclass
class Row:
  line: int          # line number in the file, as the admin sees it in the editor
  data: dict         # only the wanted columns, cleaned, ready for the serializer
  problem: str = ''  # set when the row's shape is wrong; such a row is reported, not saved

def read_xlsx(upload):
  """xlsx -> list of rows, each row a list of strings. The first row is the header."""
  try:
    workbook = load_workbook(upload, read_only=True, data_only=True)
  except (BadZipFile, InvalidFileException, KeyError, OSError):
    raise ImportFileError('Could not read the Excel file. Make sure it is a real .xlsx file.') from None

  try:
    sheet = workbook.active
    if sheet is None:
      raise ImportFileError('The workbook has no sheet to read.')
    return [['' if cell is None else str(cell) for cell in cells]
            for cells in sheet.iter_rows(values_only=True)]
  finally:
    workbook.close()

def check_upload(upload):
  if not upload.name.lower().endswith(ALLOWED_EXTENSIONS):
    allowed = ' or '.join(ALLOWED_EXTENSIONS)
    raise ImportFileError(f'Only {allowed} files are allowed.')
  if upload.size == 0:
    raise ImportFileError('The file is empty.')
  if upload.size > MAX_FILE_SIZE:
    raise ImportFileError(f'File is too large (max {MAX_FILE_SIZE // (1024 * 1024)} MB).')


def decode(raw):
  """bytes -> str. Supports UTF-8 (with or without BOM) and UTF-16 with BOM."""
  if raw.startswith((codecs.BOM_UTF16_LE, codecs.BOM_UTF16_BE)):
    encoding = 'utf-16'        # reads the BOM, picks the byte order, removes the BOM
  else:
    encoding = 'utf-8-sig'     # removes the UTF-8 BOM if present
  try:
    return raw.decode(encoding)
  except UnicodeDecodeError:
    raise ImportFileError('File must be saved as UTF-8 or UTF-16 text.') from None

def check_columns(columns, required, hint=''):
  """Shared by txt and xlsx: header names -> the same names, or an ImportFileError."""
  missing = [c for c in required if c not in columns]
  if missing:
    raise ImportFileError(f'Missing columns: {", ".join(missing)}. {hint}'.strip())

  duplicates = sorted({c for c in columns if c and columns.count(c) > 1})
  if duplicates:
    raise ImportFileError(f'Duplicate columns: {", ".join(duplicates)}.')

  return columns


def read_header(text, required):
  first_line = (text.splitlines() or [''])[0]   # handles \n, \r\n and \r line endings
  if not first_line.strip():
    raise ImportFileError(f'Line 1 must be the header: {", ".join(required)}.')

  try:
    cells = next(csv.reader([first_line], delimiter=DELIMITER))
  except csv.Error:
    raise ImportFileError('Line 1 (the header) could not be read.') from None
  columns = [cell.strip().lower() for cell in cells]

  return check_columns(columns, required, hint='Columns must be separated by commas.')  

def build_rows(numbered_cells, columns, fields):
  """Shared by txt and xlsx: (line, cells) pairs -> list[Row]."""
  rows = []

  for line, cells in numbered_cells:
    if not any(cell.strip() for cell in cells):
      continue   # blank line or only separators

    if len(rows) >= MAX_ROWS:
      raise ImportFileError(f'Too many rows (max {MAX_ROWS}).')

    problem = ''
    extra = cells[len(columns):]
    if any(cell.strip() for cell in extra):
      problem = (f'This line has {len(cells)} values but the header has {len(columns)} columns. '
                 'If a value contains a comma, put it in double quotes.')

    values = dict(zip(columns, cells))
    data = {}
    for field in fields:
      value = values.get(field, '')
      data[field] = value if field in NOT_STRIPPED else value.strip()

    rows.append(Row(line=line, data=data, problem=problem))

  if not rows:
    raise ImportFileError('The file has no data rows.')
  return rows


def read_rows(text, columns, fields):
  reader = csv.reader(io.StringIO(text, newline=''), delimiter=DELIMITER)

  def numbered_cells():
    for cells in reader:
      yield reader.line_num, cells

  try:
    next(reader)   # skip the header line
    return build_rows(numbered_cells(), columns, fields)
  except csv.Error as e:
    raise ImportFileError(f'Line {reader.line_num} could not be read: {e}') from None

def parse_xlsx(upload, required, optional):
  """xlsx -> list[Row], using the same checks as the txt path."""
  sheet_rows = read_xlsx(upload)

  if not sheet_rows or not any(cell.strip() for cell in sheet_rows[0]):
    raise ImportFileError(f'Row 1 must be the header: {", ".join(required)}.')  

  columns = [cell.strip().lower() for cell in sheet_rows[0]]
  check_columns(columns, required)

  # data starts at Excel row 2, so the line numbers match what the admin sees in Excel
  numbered_cells = enumerate(sheet_rows[1:], start=2)
  return build_rows(numbered_cells, columns, required + optional)


def parse_upload(upload, required=REQUIRED_COLUMNS, optional=OPTIONAL_COLUMNS):
  """File -> list[Row]. The default columns are the user columns; a topics import passes ('name',)."""
  check_upload(upload)

  if upload.name.lower().endswith('.xlsx'):
    return parse_xlsx(upload, required, optional)

  text = decode(upload.read())
  columns = read_header(text, required)
  return read_rows(text, columns, required + optional)