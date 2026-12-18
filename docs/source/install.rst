.. _install:

Installation
============

The Disease Normalizer is available from `PyPI <https://pypi.org/project/disease-normalizer/>`_.

.. _dependency-groups:

.. note::

    The Disease Normalizer defines four optional dependency groups in total:

    * ``etl`` provides dependencies for regenerating data from sources. Use it to load or refresh source data.
    * ``dev`` provides development dependencies, such as static code analysis. It's required for contributing to the Disease Normalizer, but otherwise unnecessary.
    * ``tests`` provides dependencies for running tests. As with ``dev``, it's mostly relevant for contributors.
    * ``docs`` provides dependencies for documentation generation. It's only relevant for contributors.

.. _wags-tails-dir:

.. note::

   Source data files are stored using the `wags-tails <https://wags-tails.readthedocs.io>`_ library within source-specific subdirectories of a designated WagsTails data directory. By default, this location is ``~/.local/share/wags_tails/``, but it can be configured by passing a Path directly to a data class on initialization, via the ``WAGS_TAILS_DIR`` environment variable, or via `XDG data environment variables <https://specifications.freedesktop.org/basedir-spec/basedir-spec-0.6.html>`_.

Docker Installation (Preferred)
-------------------------------

We recommend installing the Disease Normalizer using Docker.

Requirements
++++++++++++

* `Docker <https://docs.docker.com/get-started/get-docker/>`_

Build, (re)create, and start containers
+++++++++++++++++++++++++++++++++++++++

    docker compose up

Point your browser to http://localhost:8001/disease/.

.. _full-install:

Full Installation
-----------------

Requirements
++++++++++++

* A UNIX-like environment (e.g. MacOS, WSL, Ubuntu) with superuser permissions
* Python 3.11+
* An available Java runtime (version 8.x or newer), or Docker Desktop, if running DynamoDB locally

Package installation
++++++++++++++++++++

First, install the Disease Normalizer from PyPI: ::

    pip install "disease-normalizer[etl]"

The ``[etl]`` option installs dependencies necessary for using the ``disease.etl`` package, which performs data loading operations.

Database setup
++++++++++++++

The Disease Normalizer requires a separate database process for data storage and retrieval. See :ref:`dynamodb` for database setup.

By default, the Disease Normalizer will attempt to connect to a DynamoDB instance listening at ``http://localhost:8000``.

Load data
+++++++++

For most data sources, the Disease Normalizer can acquire necessary data automatically. However, data from the `Online Mendelian Inheritance in Man (OMIM) <https://www.omim.org/>`_, ``mimTitles.txt``, must be manually acquired. In order to access OMIM data, users must submit a request `here <https://www.omim.org/downloads>`_. Once approved, the relevant OMIM file (``mimTitles.txt``) should be renamed according to the convention ``omim_YYYYMMDD.tsv``, where ``YYYYMMDD`` indicates the date that the file was generated.

To load all other source data, and then generate normalized records, use the following shell command: ::

    disease-normalizer update --all

This will download the latest available versions of all source data files, extract and transform recognized disease concepts, load them into the database, and construct normalized concept groups.
