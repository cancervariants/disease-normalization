Usage
=====

Once installed, start an instance of the Disease Normalizer API on port 5000: ::

    uvicorn disease.main:app --port=5000

Point your browser to http://localhost:5000/disease/. You should see the SwaggerUI page demonstrating available REST endpoints.

The beginning of the response to a GET request to http://localhost:5000/disease/normalize?q=nsclc should look something like this:

.. code-block::

   {
     "query": "nsclc",
     "match_type": 60,
     "disease": {
       "id": "normalize.disease.ncit:C2926",
       "primaryCoding": {
          "id": "ncit:C2926",
          "code": "C2926",
          "system": "https://ncit.nci.nih.gov/ncitbrowser/ConceptReport.jsp?dictionary=NCI_Thesaurus&code=",
       },
       "name": "Lung Non-Small Cell Carcinoma",

       ...
     }
   }


Overview
--------

The Disease Normalizer provides two different search modes:

* **search**: for each source, find the record or records that best match the given search string. Returns :py:class:`disease records <disease.schemas.Disease>`.
* **normalize**: find the normalized concept that best matches the given search string. Return a merged record that incorporates data from all associated records from each source. Returns a normalized disease object.

REST endpoints
--------------

OpenAPI documentation for the REST endpoints is available under the ``/disease`` path (e.g., with default service parameters, at ``http://localhost:8000/disease``), describing endpoint parameters and response objects, and providing some minimal example queries. A live instance is available at `https://normalize.cancervariants.org/disease <https://normalize.cancervariants.org/disease>`_.

The individual endpoints are:

* ``/disease/search``
* ``/disease/normalize``

Internal Python API
-------------------

Each search mode can be accessed directly within Python using the :py:mod:`query API<disease.query>`:

.. code-block:: pycon

    >>> from disease.database import create_db
    >>> from disease.query import QueryHandler
    >>> q = QueryHandler(create_db())
    >>> normalized_response = q.normalize('NSCLC')
    >>> normalized_response
    >>> normalized_response.match_type
    <MatchType.ALIAS: 60>
    >>> normalized_response.disease.name
    'Lung Non-Small Cell Carcinoma'

Critically, the ``QueryHandler`` class must receive a database interface instance as its first argument. The most straightforward way to construct a database instance, as demonstrated above, is with the :py:meth:`create_db() <disease.database.database.create_db>` method. This method tries to build a database connection based on a number of conditions, which are resolved in the following order:

1) if environment variable ``DISEASE_NORM_ENV`` is set to a value, or if the ``aws_instance`` method argument is True, try to create a cloud DynamoDB connection
2) if ``db_url`` is provided, use it as the DynamoDB endpoint
3) if ``DISEASE_NORM_DB_URL`` is set, use it as the DynamoDB endpoint
4) otherwise, use the default DynamoDB endpoint, ``http://localhost:8000``

You can also instantiate the DynamoDB client directly:

.. code-block:: python

    from disease.database.dynamodb import DynamoDbDatabase
    from disease.query import QueryHandler

    db = DynamoDbDatabase("http://localhost:8000")
    q = QueryHandler(db)

See the API documentation for the :py:mod:`database <disease.database.database>` and :py:mod:`DynamoDB <disease.database.dynamodb>` modules for more details.

Inputs
------

Disease labels and aliases may sometimes be ambiguous or conflicting, particularly when provided as abbreviations for longer terms. As described below, the Disease Normalizer will return the "best available" match where multiple are available, but users are advised to use concept identifiers or current, approved HGNC symbols where available.

Match types
-----------

The **best match** for a search string is determined by which fields in a disease record that it matches against. The Disease Normalizer will first try to match a search string against known concept IDs and disease terms, then aliases, etc. Matches are case-insensitive but must otherwise be exact.

.. autoclass:: disease.schemas.MatchType
    :members:
    :undoc-members:
    :show-inheritance:
    :noindex:

.. note::

    The `FUZZY_MATCH` Match Type is not currently used by the Disease Normalizer.

.. _configuration:

Configuration
-------------

Use the ``DISEASE_NORMALIZER_ENV`` environment variable to set the application environment (e.g. for establishing logging settings). The effects of this are currently limited, pending finalization of our internal production infrastructure.

.. code-block:: shell

    export DISEASE_NORMALIZER_ENV=prod
